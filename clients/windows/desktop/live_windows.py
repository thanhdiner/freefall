"""Windows audio path for the original Freefall LiveAgent, independent of Whisper."""
import asyncio
from io import BytesIO
from PIL import Image, ImageChops
from contextlib import ExitStack
from dataclasses import dataclass, field
import json
import re
import threading

from freefall.config import Config
from freefall.live.base import resample_pcm16
from freefall.live.resolve import ProviderGrounder
from freefall.server.session import HEADER
from voice import RATE, input_stream, level


@dataclass(frozen=True)
class Backend:
    vendor: str
    model: str
    planner: str
    grounder: str
    env: str


BACKENDS = {
    "Gemini Live": Backend("gemini", "gemini-4-live", "gemini:gemini-3.1-flash-lite",
                           "gemini-computer-use:gemini-3.5-flash-lite", "GEMINI_API_KEY"),
    "OpenAI Realtime": Backend("openai", "gpt-realtime-2.1", "openai:gpt-6-luna",
                               "openai:gpt-6-luna", "OPENAI_API_KEY"),
    "Qwen (thử nghiệm)": Backend("qwen", "qwen3.8-omni-flash-realtime",
                               "openai-compatible:qwen-vl-plus", "openai-compatible:qwen-vl-plus",
                               "DASHSCOPE_API_KEY"),
}


@dataclass(frozen=True)
class LiveSettings:
    name: str
    model: str
    key: str = field(repr=False)
    device: int | None = None
    speak: bool = True
    overlay: int = 0
    playback: "Playback | None" = field(default=None, repr=False, compare=False)

    def validate(self):
        if self.name not in BACKENDS or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", self.model):
            raise ValueError("Tên model Live không hợp lệ.")
        if not self.key.strip() or not self.key.isascii() or not self.key.isprintable():
            raise ValueError(f"Nhập API key riêng của {self.name}. Key Din Desk không dùng được cho Live.")

    def config(self, options):
        self.validate()
        backend = BACKENDS[self.name]
        cfg = Config(provider=backend.planner, grounder=backend.grounder,
                     live_provider=f"{backend.vendor}:{self.model}", **options)
        allowed = {"dashscope", "openai-compatible"} if backend.vendor == "qwen" else {backend.vendor}
        cfg.api_key = lambda vendor: self.key if vendor in allowed else None
        # Never forward a pasted provider key to a machine-level URL override.
        cfg.base_urls["openai-compatible"] = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
        cfg.base_url = lambda vendor: cfg.base_urls.get(vendor, "")
        return "live-" + backend.vendor, cfg


class Playback:
    """Bound output latency and discard unplayed speech immediately on interruption."""
    def __init__(self, enabled=True):
        self.pcm = bytearray()
        self.lock = threading.Lock()
        self.enabled = enabled

    def set_enabled(self, enabled):
        with self.lock:
            self.enabled = enabled
            if not enabled:
                self.pcm.clear()

    def append(self, data):
        with self.lock:
            if not self.enabled:
                return
            self.pcm.extend(data)
            del self.pcm[:-24_000 * 2 * 20]

    def clear(self):
        with self.lock:
            self.pcm.clear()

    def render(self, out, frames, timing, status):
        size = frames * 2
        with self.lock:
            chunk = bytes(self.pcm[:size])
            del self.pcm[:size]
        out[:] = chunk.ljust(size, b"\0")


def control_label(target):
    roles = {"nút": "button", "button": "button", "ô nhập": "field", "field": "field",
             "tab": "tab", "link": "link", "liên kết": "link", "menu item": "menuitem"}
    label = target.strip()
    role = "any"
    for prefix, kind in roles.items():
        if label.lower().startswith(prefix + " "):
            label, role = label[len(prefix):].strip(), kind
            break
        if prefix in ("button", "field", "link", "tab") and label.lower().endswith(" " + prefix):
            label, role = label[:-len(prefix)].strip(), kind
            break
    return role, label.strip('“”"\'')


class WindowsGrounder:
    """Prefer a unique hit-tested foreground control before sending a frame for vision."""
    def __init__(self, primary, fallback, emit, locate=None):
        self.primary, self.fallback, self.emit = primary, fallback, emit
        self.locate_control = locate
        self.name = "windows-uia"

    async def locate(self, target, frame):
        if self.locate_control:
            result = await self.locate_control(*control_label(target))
            if result in ("ambiguous", "changed"):
                self.emit("control", "Có nhiều mục trùng tên hoặc cửa sổ vừa đổi")
                return None
            if result != "miss":
                x, y, width, height = map(int, result.split())
                if not (0 <= x < width and 0 <= y < height):
                    return None
                self.name = "windows-uia"
                self.emit("control", "Đã định vị bằng Windows UI Automation")
                return x * frame.width // width, y * frame.height // height
        if self.primary is not None:
            try:
                async with asyncio.timeout(7 if self.fallback else 14):
                    point = await self.primary.locate(target, frame)
                self.name = self.primary.name
                return point
            except Exception:
                if self.fallback is None:
                    raise
                self.emit("control", "Đang thử tìm bằng model ảnh dự phòng…")
        if self.fallback is None:
            return None
        self.name = self.fallback.name
        return await self.fallback.locate(target, frame)


def same_target(before, after, x, y):
    """Compare only the target area, ignoring activity elsewhere on the desktop."""
    if not before or not after or (before.width, before.height) != (after.width, after.height):
        return False
    if any(before.meta.get(k) != after.meta.get(k) for k in ("display", "region", "scale")):
        return False
    if not (0 <= x < after.width and 0 <= y < after.height):
        return False
    if before.jpeg == after.jpeg:
        return True
    box = (max(0, x - 24), max(0, y - 16), min(after.width, x + 25), min(after.height, y + 17))
    with Image.open(BytesIO(before.jpeg)) as a, Image.open(BytesIO(after.jpeg)) as b:
        diff = ImageChops.difference(a.crop(box).convert("RGB"), b.crop(box).convert("RGB"))
        # Ignore JPEG noise, but even a small icon changing should stop the click.
        return sum(sum(channel.histogram()[24:]) for channel in diff.split()) < 24


def clear_overlay(hwnd, frame, points):
    """The capture-excluded mic bar still receives clicks. Move it without taking focus."""
    import win32api
    import win32con
    import win32gui
    if not win32gui.IsWindowVisible(hwnd):
        return True
    width, height = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
    targets = [((p.x + .5) * width / frame.width, (p.y + .5) * height / frame.height) for p in points]
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    w, h = right - left, bottom - top

    def clear(x, y):
        return all(not (x - 6 <= px < x + w + 6 and y - 6 <= py < y + h + 6) for px, py in targets)

    if clear(left, top):
        return True
    for x, y in ((left, height - h - 64), (left, 24), (12, 24), (width - w - 12, 24)):
        if y >= 0 and clear(x, y):
            win32gui.SetWindowPos(hwnd, 0, x, y, 0, 0,
                                  win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE | win32con.SWP_NOZORDER)
            return clear(*win32gui.GetWindowRect(hwnd)[:2])
    return False


async def verify_points(session, child, bridge, points, overlay=0):
    ring = session.ring
    frames = {f.seq: f for f in ring.latest(session.cfg.ring_size)}
    if not frames or any(p.frame_seq not in frames for p in points):
        return False
    if overlay and not clear_overlay(overlay, ring.newest(), points):
        return False
    seq = ring.seq
    if bridge.can_refresh:
        child.stdin.write(b"REFRESH\n")
        await child.stdin.drain()
    # Older clients still send a periodic frame. Wait for its metadata too.
    latest = await ring.wait_for(lambda f: f.seq > seq and "captured" in f.meta, timeout=1.6)
    if latest is None:
        return False
    latest = ring.newest()
    return all(same_target(frames[p.frame_seq], latest, p.x, p.y) for p in points)


class LiveSocket:
    """Consume Live events in the audio host. Forward all control traffic to Rust."""
    def __init__(self, ws, emit, speaker):
        self.ws, self.emit, self.speaker = ws, emit, speaker
        self.failure = ""
        self.pending_controls = 0
        self.dry_run = True
        self.can_refresh = False
        self.locate = None

    def control(self, name, result):
        # Never put tool arguments, typed text or raw provider errors on the overlay.
        if result is None:
            self.pending_controls += 1
            msg = "Đang tìm trên màn hình…" if name == "find" else "Đang xử lý lệnh điều khiển…"
        else:
            self.pending_controls = max(0, self.pending_controls - 1)
            error = str(result.get("error", "")).lower()
            if "stale_target" in error:
                msg = "Đã dừng bấm • Cần xác định lại vị trí"
            elif result.get("found") is False or error.startswith("could not find"):
                msg = "Không tìm thấy mục trên màn hình"
            elif result.get("ok"):
                msg = "Đã tìm thấy mục" if name == "find" else "✓ Windows đã nhận lệnh"
                if self.dry_run:
                    msg = "✓ Đã mô phỏng lệnh"
            elif "denied" in error or "not confirmed" in error:
                msg = "Lệnh bị chặn hoặc chưa được xác nhận"
            elif "busy" in error:
                msg = "Đang bận với lệnh khác"
            elif "cancelled" in error:
                msg = "Đã ngắt lệnh"
            elif error.startswith(("bad ", "invalid", "unknown ref", "not a command")):
                msg = "AI gửi lệnh không hợp lệ"
            else:
                msg = "Không thực hiện được lệnh"
        self.emit("control", msg)

    def __getattr__(self, name):
        return getattr(self.ws, name)

    def __aiter__(self):
        return self.ws.__aiter__()

    async def send(self, data):
        if isinstance(data, bytes):
            if len(data) >= HEADER.size and data[0] == 3:
                self.speaker.append(data[HEADER.size:])
                return
        else:
            event = json.loads(data)
            kind, item = event.get("type"), event.get("data", {})
            if kind == "live.transcript":
                if item.get("role") == "user":
                    self.emit("heard" if item.get("final") else "live_text", item["text"])
                else:
                    self.emit("live_reply", item["text"])
                    self.emit("status", "Live • Đang nghe" if item.get("final") else "Live • AI trả lời")
                return
            if kind == "live.activity":
                if item.get("interrupted"):
                    self.speaker.clear()
                if item.get("who") == "user":
                    if item.get("active") and not self.pending_controls:
                        self.emit("control", "Chưa có lệnh điều khiển")
                    self.emit("status", "Live • Bạn đang nói" if item.get("active") else "Live • Đang xử lý")
                return
            if kind == "live.state":
                if not item.get("on"):
                    self.failure = item.get("error") or "Phiên Live đã đóng."
                return
        await self.ws.send(data)


async def offline_check(agent, stop, emit):
    """Feed a test tone and verify the full Live model/tool round trip on fakes."""
    emit("status", "Thử Live • Âm thanh và màn hình mô phỏng")
    for i in range(100):
        if stop.is_set():
            return
        if i < 24:
            agent.feed_audio((b"\x00\x16" if i < 10 else b"\0\0") * 720)
        await asyncio.sleep(.03)
        passed = {name for name, result in agent.backend.results if result.get("ok")}
        if agent.backend.frames_sent and {"windows_action", "say"} <= passed:
            emit("answer", "✓ Live offline đã nhận âm thanh, ảnh và mô phỏng phím Win. Chưa kiểm tra API thật.")
            return
    raise RuntimeError("Chưa nhận đủ âm thanh, khung hình, lệnh điều khiển và phản hồi Live.")


async def stream_live(settings, hub, child, bridge, stop, emit, screen_ready, *, offline=False):
    """The Rust client has granted consent. Start the backend before opening any real device."""
    if len(hub.sessions) != 1:
        raise RuntimeError("Không tìm thấy phiên Freefall Live.")
    session = next(iter(hub.sessions))
    if not offline:
        emit("status", "Đang kết nối " + settings.name + "…")
    try:
        await asyncio.wait_for(session.live_start(speak=settings.speak), 30)
    except TimeoutError:
        raise RuntimeError("Kết nối Live quá 30 giây. Kiểm tra mạng và model.") from None
    agent = session.live
    if agent is None:
        raise RuntimeError(bridge.failure or "Không thể khởi động Live.")
    bridge.dry_run = session.mode == "dry-run"
    agent.on_control = bridge.control
    # The Windows client can only return UIA elements for a bound app.
    # A full desktop would otherwise poll an empty tree for 1.5s per click.
    if not session.target_app:
        agent.resolver.ax_query = None
        agent.verify_points = lambda points: verify_points(session, child, bridge, points, settings.overlay)
    if not offline:
        if session.mode == "drive" and session.consent:
            emit("control", "Đã cấp quyền • Chưa có lệnh điều khiển")
        else:
            emit("control", "Chưa có quyền điều khiển Windows")
        fallback = ProviderGrounder(session.cfg.provider, session.cfg) if settings.name == "Gemini Live" else None
        agent.resolver.grounder = WindowsGrounder(agent.resolver.grounder, fallback, emit, bridge.locate)
    if stop.is_set():
        return
    child.stdin.write(b"LIVE\n")
    await child.stdin.drain()
    await asyncio.wait_for(screen_ready.wait(), 10)
    if offline:
        return await offline_check(agent, stop, emit)
    with ExitStack() as stack:
        output = None
        mic = stack.enter_context(input_stream(settings.device))
        emit("status", "Live • Mic và màn hình đang bật")
        while not stop.is_set():
            if settings.speak and bridge.speaker.enabled and output is None:
                import sounddevice as sd
                try:
                    output = stack.enter_context(sd.RawOutputStream(
                        samplerate=24000, channels=1, dtype="int16",
                        blocksize=480, callback=bridge.speaker.render))
                except (sd.PortAudioError, OSError, ValueError):
                    bridge.speaker.set_enabled(False)
                    emit("speaker_error", "Không mở được loa • AI vẫn trả lời bằng chữ")
            if bridge.failure or session.live is not agent or any(t.done() for t in agent.loops):
                raise RuntimeError(bridge.failure or "Luồng Live bị ngắt. Hãy kết nối lại.")
            if agent.metrics.errors:
                raise RuntimeError("Live: " + agent.metrics.errors[-1][:180])
            pcm, overflow = await asyncio.to_thread(mic.read, 480)
            if stop.is_set():
                break
            if overflow:
                raise RuntimeError("Mic bị mất mẫu. Chọn lại mic rồi bật Live.")
            emit("level", level(pcm))
            agent.feed_audio(resample_pcm16(pcm, RATE, 24000))
