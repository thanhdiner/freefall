"""Microphone and local speech recognition. No raw audio goes to the Brain."""
import asyncio
import ctypes
import queue
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import threading

from freefall.audio.utterance import clean_transcript, is_stop
from freefall.audio.vad import EnergyVAD, rms_dbfs

from engine import MODEL, run_task

RATE = 16000


@lru_cache(maxsize=1)
def recognizer():
    from faster_whisper import WhisperModel
    return WhisperModel(str(MODEL), device="cpu", compute_type="int8", cpu_threads=4,
                        local_files_only=True)


def transcribe(pcm, language="vi", *, draft=False):
    import numpy as np
    audio = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768
    segments, _ = recognizer().transcribe(audio, language=language, beam_size=1 if draft else 2,
                                         temperature=0,
                                         vad_filter=True, condition_on_previous_text=False)
    return clean_transcript(" ".join(s.text for s in segments))


class Captions:
    """Keep reading mic blocks while one local preview decodes. Never queue stale audio."""

    def __init__(self, stop, emit):
        self.stop, self.emit = stop, emit
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.pending = None
        self.next_size = RATE * 2

    def update(self, pcm):
        if self.pending is not None:
            if not self.pending.done():
                return
            if not self.pending.exception() and not self.stop.is_set():
                text = self.pending.result()
                if text:
                    self.emit("partial", text)
            self.pending = None
        if len(pcm) >= self.next_size and not self.stop.is_set():
            self.next_size = len(pcm) + RATE * 2
            self.pending = self.pool.submit(transcribe, bytes(pcm[-RATE*16:]), draft=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.pool.shutdown(wait=True, cancel_futures=True)


def end_of_sentence(blocks, status, captions=None):
    gate = EnergyVAD(hangover_ms=700)
    for pcm in blocks:
        for event in gate.feed(pcm, emit_speech=False):
            if event.kind == "start":
                status("Đang nghe bạn nói…")
            elif event.kind == "end":
                return event.pcm
        if captions is not None:
            captions.update(gate.utterance())
    return b""


def microphones():
    import sounddevice as sd
    choices = {"Mặc định của Windows": None}
    hosts = sd.query_hostapis()
    devices = list(enumerate(sd.query_devices()))
    # Prefer full DirectSound names. MME truncates long device names.
    for host in ("Windows DirectSound", "MME", "Windows WASAPI"):
        for i, info in devices:
            if not info["max_input_channels"] or hosts[info["hostapi"]]["name"] != host:
                continue
            name = info["name"]
            if name in ("Primary Sound Capture Driver", "Microsoft Sound Mapper - Input"):
                continue
            if host == "MME" and any(k.startswith(name) for k in choices):
                continue
            if name in choices and host != "Windows DirectSound":
                continue
            try:
                sd.check_input_settings(device=i, samplerate=RATE, channels=1, dtype="int16")
            except sd.PortAudioError:
                continue
            choices[name if name not in choices else f"{name} ({i})"] = i
    return choices


class Microphone:
    """Consume actual PortAudio callbacks, with at most 1.5 s of buffered audio."""

    def __init__(self, device):
        import sounddevice as sd
        self.frames = queue.Queue(maxsize=50)
        self.overrun = threading.Event()
        self.stream = sd.RawInputStream(
            device=device, samplerate=RATE, channels=1, dtype="int16",
            blocksize=480, callback=self.on_audio)

    def on_audio(self, data, frames, timing, status):
        try:
            self.frames.put_nowait((bytes(data), bool(status.input_overflow)))
        except queue.Full:
            self.overrun.set()

    def __enter__(self):
        self.stream.__enter__()
        return self

    def __exit__(self, *args):
        self.stream.__exit__(*args)

    def read(self, frames):
        try:
            pcm, overflow = self.frames.get(timeout=2)
        except queue.Empty as exc:
            raise RuntimeError("Mic không trả dữ liệu. Hãy chọn mic khác.") from exc
        return pcm, overflow or self.overrun.is_set() or len(pcm) != frames * 2


def input_stream(device):
    return Microphone(device)


def level(pcm):
    return min(100, max(0, (rms_dbfs(bytes(pcm)) + 60) * 100 / 60))


def test_level(device, stop, emit):
    audio = bytearray()
    with Captions(stop, emit) as captions, input_stream(device) as stream:
        for _ in range(167):
            if stop.is_set():
                return
            pcm, overflow = stream.read(480)
            if overflow:
                raise RuntimeError("Mất mẫu âm thanh. Hãy thử lại.")
            audio.extend(pcm)
            emit("level", level(pcm))
            captions.update(audio)
    if stop.is_set():
        return
    emit("status", "Đang nhận dạng tiếng Việt…")
    text = transcribe(audio)
    if not stop.is_set():
        if text:
            emit("heard", text)
            emit("meter_result", "Thử mic thành công. Câu này chỉ hiển thị trên máy.")
        else:
            emit("missed", "Chưa nghe rõ. Thử nói gần mic hoặc chọn mic khác.")


def record(stop, release, status, device, emit):
    with Captions(stop, emit) as captions, input_stream(device) as stream:
        def blocks():
            while not stop.is_set() and not release.is_set():
                data, overflow = stream.read(480)
                if overflow:
                    raise RuntimeError("Mất mẫu âm thanh. Vui lòng thử lại.")
                emit("level", level(data))
                yield bytes(data)

        if release is MANUAL_OFF:
            status("Mic bật   •   Chờ bạn nói")
            return end_of_sentence(blocks(), status, captions)
        status("Đang nghe   •   Thả phím để gửi")
        import itertools
        audio = bytearray()
        for block in itertools.islice(blocks(), 667):
            audio.extend(block)
            captions.update(audio)
        return bytes(audio)


MANUAL_OFF = threading.Event()


def listen(settings, stop, release, emit, device=None, *, automatic=False):
    if settings[0] == "Desktop":
        from desktop_session import conversation
        def talk(send):
            listen_loop(settings, stop, release, emit, device, send)
        asyncio.run(conversation(settings[2], stop, emit, talk, automatic=automatic))
    else:
        listen_loop(settings, stop, release, emit, device)


def listen_loop(settings, stop, release, emit, device, send=None):
    def status(message):
        emit("status", message)

    status("Đang nạp Whisper trên máy…")
    recognizer()
    while not stop.is_set():
        status("Đang mở mic…")
        pcm = record(stop, release, status, device, emit)
        emit("level", 0)
        if stop.is_set():
            break
        status("Đã thu âm   •   Đang nhận dạng…")
        text = transcribe(pcm) if pcm else ""
        if stop.is_set():
            break
        if not text:
            emit("missed", "Chưa nghe rõ. Chưa gửi lệnh.")
        else:
            emit("heard", text)
            if is_stop(text) or text.casefold().strip(" .!?") in {"dừng", "dừng lại", "tắt mic", "ngừng nghe"}:
                break
            if settings[0] == "Background":
                status("Xác nhận thao tác nền")
                prompt = f"Cho phép thao tác thật trong {settings[1]}?\n\n{text}"
                if ctypes.windll.user32.MessageBoxW(None, prompt, "Freefall • Background", 0x40134) != 6:
                    break
            if stop.is_set():
                break
            if send is not None:
                status("Đang gửi lệnh…")
                answer = send(text)
            else:
                status("Đang kết nối Brain…")
                answer = asyncio.run(run_task(text, *settings, stop, status))
            emit("answer", answer)
            if "Esc pressed twice" in answer or stop.is_set():
                break
        if release is not MANUAL_OFF:
            break
