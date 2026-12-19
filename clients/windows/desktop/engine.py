"""One local Brain and one bound Windows client for each utterance."""
import asyncio
import os
from pathlib import Path
import re
import subprocess
import tempfile

import psutil
from websockets.asyncio.server import serve

from dindesk import DinConfig, DinDesk
from freefall.config import Config
from freefall.server import Hub

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CLIENT = HERE.parents[1] / "target/debug/freefall-windows.exe"
MODEL = ROOT / ".venv/whisper-small"
MODES = ("Demo", "Desktop", "Live", "Dry-run", "Background", "Drive")


def validate(mode, target, key):
    if mode not in MODES:
        raise ValueError("Chế độ không hợp lệ.")
    if mode == "Demo":
        return
    if not key:
        raise ValueError("Nhập DeepSeek API key trong Cài đặt.")
    if mode in ("Desktop", "Live") and target:
        raise ValueError("Desktop không dùng ứng dụng đích.")
    if target and not re.fullmatch(r"[\w .-]{1,100}", target):
        raise ValueError("Chỉ nhập tên tiến trình, ví dụ notepad.")
    if mode in ("Drive", "Background") and not target:
        raise ValueError("Chọn ứng dụng đích cho thao tác thật, ví dụ notepad.")


async def run_task(text, mode, target, key, stop, status):
    validate(mode, target, key)
    if mode in ("Desktop", "Live"):
        raise ValueError("Desktop cần phiên đã cấp quyền.")
    demo = mode == "Demo"
    with tempfile.TemporaryDirectory(prefix="freefall-") as data:
        options = dict(decider="fake" if demo else "local", data_dir=data,
                       drive_allowed=mode == "Drive", app_notes=False, stt_language="vi")
        if demo:
            cfg = Config(provider="fake:demo", **options)
        elif isinstance(key, DinDesk):
            if DinDesk.connect() != key:
                raise RuntimeError("Cấu hình Din Desk đã đổi. Hãy bật lại mic.")
            cfg = DinConfig(key, **options)
        else:
            cfg = Config(provider="deepseek:deepseek-flash", **options)
            cfg.api_key = lambda vendor: key if vendor == "deepseek" else None
        hub = Hub(cfg)
        child = None
        active = None

        async def accept(ws):
            nonlocal active
            # The listener lives for one task. Refuse any other local process.
            if stop.is_set() or child is None or active is not None or child.returncode is not None:
                await ws.close(1008)
                return
            sockets = psutil.Process(child.pid).net_connections(kind="tcp4")
            if not any(c.laddr == ws.remote_address and c.raddr == ws.local_address for c in sockets):
                await ws.close(1008)
                return
            active = ws
            status("Đang xử lý   ·   Esc × 2 để dừng")
            await hub.websocket(ws)

        async with serve(accept, "127.0.0.1", 0, origins=[None], max_size=8 << 20) as server:
            port = server.sockets[0].getsockname()[1]
            args = [str(CLIENT), "--desktop"]
            if mode == "Drive":
                args.append("--ask-drive")
                status("Chờ bạn cấp quyền Drive")
            args.extend(["--brain", f"ws://127.0.0.1:{port}/v1/session", "--seconds", "90"])
            if demo:
                args.append("--fake")
            else:
                if target:
                    args.extend(["--private", target])
                if mode == "Background":
                    args.extend(["--mode", "background"])
            if stop.is_set():
                return "Đã dừng"
            env = {k: v for k, v in os.environ.items() if k.upper() != "DEEPSEEK_API_KEY"}
            child = await asyncio.create_subprocess_exec(
                *args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, creationflags=subprocess.CREATE_NO_WINDOW)
            result = asyncio.create_task(child.communicate((" ".join(text.split()) + "\n").encode()))
            try:
                while not result.done():
                    await asyncio.wait([result], timeout=.1)
                    if stop.is_set() and child.returncode is None:
                        if active is not None:
                            # Let the client unwind its hooks and release held input.
                            await active.close()
                        else:
                            child.terminate()
                        await result
                        return "Đã dừng"
                out, err = result.result()
                lines = out.decode(errors="replace").splitlines()
                if child.returncode:
                    errors = err.decode(errors="replace").splitlines()
                    raise RuntimeError(errors[-1] if errors else "Client dừng bất ngờ")
                return "\n".join(lines[1:]) or "Đã hoàn tất"
            finally:
                if child.returncode is None:
                    if active is not None:
                        await active.close()
                    else:
                        child.terminate()
                    await child.wait()
