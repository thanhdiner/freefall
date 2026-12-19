"""An explicitly authorized, persistent Windows voice session."""
import asyncio
import os
import subprocess
import tempfile
import uuid

import psutil
from websockets.asyncio.server import serve

from dindesk import DinConfig, DinDesk
from engine import CLIENT
from live_windows import LiveSettings, LiveSocket, Playback, stream_live
from freefall.config import Config
from freefall.server import Hub

ACTIONS = {
    "click": "Nhấp chuột", "double": "Nhấp đúp", "scroll": "Cuộn trang",
    "drag": "Kéo thả", "move": "Di chuyển chuột", "press": "Nhấn phím",
    "type": "Nhập văn bản", "wait": "Chờ giao diện", "hold": "Giữ phím",
    "release": "Nhả phím", "inspect": "Xem chi tiết", "open": "Mở ứng dụng",
}


def dismiss_dialog(pid):
    import win32gui
    import win32process
    def close(hwnd, _):
        if (win32gui.IsWindow(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                and win32gui.GetClassName(hwnd) == "#32770"
                and win32gui.GetWindowText(hwnd) == "Freefall • Desktop"):
            win32gui.PostMessage(hwnd, 0x111, 7, 0)  # WM_COMMAND / IDNO (Yes-No ignores WM_CLOSE)
    win32gui.EnumWindows(close, None)


async def conversation(key, stop, emit, talk, *, offline=False, automatic=False):
    """Run blocking audio in its own thread. Only the bound Rust child can use this Hub."""
    loop = asyncio.get_running_loop()
    live = isinstance(key, LiveSettings)
    automatic = automatic and not offline
    screen_ready = asyncio.Event()
    active = child = None
    ready = asyncio.Event()
    pending = None
    focus_queries = {}
    locations = {}
    replies = []

    async def locate(role, label):
        if stop.is_set() or child.returncode is not None or not label.isprintable() or len(label) > 180:
            return "miss"
        token = uuid.uuid4().hex
        future = locations[token] = loop.create_future()
        try:
            child.stdin.write(f"LOCATE {token} {role} {label}\n".encode("utf-8"))
            async with asyncio.timeout(.9):
                await child.stdin.drain()
                return await future
        except (TimeoutError, OSError):
            return "miss"
        finally:
            locations.pop(token, None)

    async def focused_field():
        if stop.is_set() or child.returncode is not None:
            return None
        token = uuid.uuid4().hex
        future = focus_queries[token] = loop.create_future()
        try:
            child.stdin.write(f"FOCUS {token}\n".encode("ascii"))
            async with asyncio.timeout(1.2):
                await child.stdin.drain()
                return await future
        except TimeoutError:
            return "timeout"
        except OSError:
            return None
        finally:
            focus_queries.pop(token, None)

    async def accept(ws):
        nonlocal active
        if stop.is_set() or child is None or active or child.returncode is not None:
            await ws.close(1008)
            return
        sockets = psutil.Process(child.pid).net_connections(kind="tcp4")
        if not any(c.laddr == ws.remote_address and c.raddr == ws.local_address for c in sockets):
            await ws.close(1008)
            return
        active = LiveSocket(ws, emit, key.playback or Playback()) if live else ws
        await hub.websocket(active)

    async def commands():
        nonlocal pending
        while line := await child.stdout.readline():
            kind, _, value = line.decode(errors="replace").strip().partition(" ")
            if kind == "READY":
                if live:
                    active.can_refresh = "refresh" in value.split()
                    if "locate" in value.split():
                        active.locate = locate
                ready.set()
            elif kind == "LIVE":
                screen_ready.set()
            elif kind in ("FOCUS", "LOCATED"):
                token, _, field = value.partition(" ")
                future = (focus_queries if kind == "FOCUS" else locations).get(token)
                if future is not None and not future.done():
                    future.set_result(field)
            elif kind == "STATUS":
                emit("status", value)
            elif kind == "ACTION" and value in ACTIONS:
                emit("action", ACTIONS[value])
            elif kind == "SAY":
                if not live:
                    replies.append(value)
                emit("answer", value)
            elif kind == "END" and pending is not None:
                if value != "ok":
                    replies.append("Tác vụ dừng hoặc có thao tác chưa thành công.")
                pending.set_result("\n".join(replies) or "Đã hoàn tất • Sẵn sàng nghe tiếp")
                pending = None
            elif kind == "STOP":
                emit("answer", "Đã dừng phiên bằng Esc hai lần.")
                return
        if await child.wait() and not stop.is_set():
            error = (await child.stderr.read()).decode(errors="replace").strip()
            raise RuntimeError(error[-300:] or "Không khởi động được Desktop.")

    async def submit(text):
        nonlocal pending
        if stop.is_set() or pending is not None:
            raise RuntimeError("Phiên đã dừng hoặc đang bận.")
        if isinstance(key, DinDesk) and DinDesk.connect() != key:
            raise RuntimeError("Din Desk đã thay đổi. Hãy bật lại mic.")
        replies.clear()
        pending = loop.create_future()
        child.stdin.write((" ".join(text.split()) + "\n").encode())
        await child.stdin.drain()
        return await pending

    def send(text):
        return asyncio.run_coroutine_threadsafe(submit(text), loop).result(timeout=130)

    with tempfile.TemporaryDirectory(prefix="freefall-session-") as folder:
        options = dict(data_dir=folder, decider="local", drive_allowed=not offline, app_notes=False, stt_language="vi")
        if live and offline:
            provider = "offline-live"
            cfg = Config(provider="fake:demo", live_provider="fake:windows-check", grounder="", **options)
        elif live:
            provider, cfg = key.config(options)
        elif offline:
            provider = "offline-test"
            cfg = Config(provider="fake:demo", **options)
        elif isinstance(key, DinDesk):
            provider = key.model
            cfg = DinConfig(key, **options)
        else:
            if not key:
                raise ValueError("Thiếu DeepSeek API key.")
            provider = "deepseek-flash"
            cfg = Config(provider="deepseek:deepseek-flash", **options)
            cfg.api_key = lambda vendor: key if vendor == "deepseek" else None
        cfg.confirmations = not automatic
        hub = Hub(cfg)
        async with serve(accept, "127.0.0.1", 0, origins=[None], max_size=8 << 20) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/session"
            env = {k:v for k,v in os.environ.items() if not k.upper().endswith("_API_KEY")}
            env.pop("FREEFALL_VOICE_AUTOMATIC", None)
            if automatic:
                env["FREEFALL_VOICE_AUTOMATIC"] = url
                emit("status", "Đang mở phiên toàn quyền…")
            elif not offline:
                emit("status", "Chờ cấp quyền Live…" if live else "Chờ cấp quyền Desktop…")
            child = await asyncio.create_subprocess_exec(
                str(CLIENT), "--voice-session", url, provider,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW,
                env=env)
            reader = asyncio.create_task(commands())
            worker = None
            try:
                while not stop.is_set():
                    if reader.done():
                        return reader.result()
                    if ready.is_set() and worker is None:
                        if not offline and len(hub.sessions) == 1:
                            session = next(iter(hub.sessions))
                            session.windows_automatic = automatic
                            session.windows_focus = focused_field
                        if live:
                            worker = asyncio.create_task(stream_live(key, hub, child, active, stop, emit, screen_ready, offline=offline))
                        else:
                            worker = asyncio.create_task(asyncio.to_thread(talk, send))
                    if worker is not None and worker.done():
                        return worker.result()
                    await asyncio.sleep(.05)
            finally:
                stop.set()
                if pending is not None and not pending.done():
                    pending.set_result("Đã dừng")
                if live and worker is not None and not worker.done():
                    worker.cancel()
                child.stdin.close()
                # Stop may race the creation of the native consent dialog.
                # Close only our child's dialog, never approve on behalf of the user.
                while child.returncode is None:
                    if not offline:
                        dismiss_dialog(child.pid)
                    if active is not None:
                        await active.close()
                    try:
                        await asyncio.wait_for(child.wait(), timeout=.15)
                    except TimeoutError:
                        continue
                if worker is not None:
                    await asyncio.gather(worker, return_exceptions=True)
                await asyncio.gather(reader, return_exceptions=True)
