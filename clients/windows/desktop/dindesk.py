"""Read the local Din Desk connection without exporting secrets or launching a shell."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import secrets

import psutil
from PIL import Image, ImageDraw, ImageFont

from freefall.config import Config
from freefall.providers import get_provider
from freefall.types import Frame, Message


@dataclass(frozen=True)
class DinDesk:
    model: str
    port: int
    key: str = field(repr=False)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    @classmethod
    def connect(cls):
        import win32crypt
        root = Path(os.environ["LOCALAPPDATA"]) / "DinDesk"
        try:
            data = (root / "settings.protected").read_bytes()
            settings = json.loads(win32crypt.CryptUnprotectData(data, None, None, None, 1)[1])
            model, port, key = settings["Provider"], int(settings["Port"]), settings["ApiKey"]
            if model not in ("muse", "gemini") or not 1024 <= port <= 65535:
                raise ValueError()
            if not isinstance(key, str) or not key.strip() or not key.isprintable():
                raise ValueError()
            expiry = settings.get("ApiKeyExpiresAt")
            if expiry and datetime.fromisoformat(expiry).astimezone(timezone.utc) <= datetime.now(timezone.utc):
                raise RuntimeError("Key hết hạn. Hãy đổi API key trong Din Desk.")
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("Không đọc được cài đặt Din Desk. Hãy mở Din Desk và kết nối tài khoản.") from None
        owner = next((s.pid for s in psutil.net_connections(kind="tcp4")
                      if s.status == psutil.CONN_LISTEN and s.laddr == ("127.0.0.1", port)), None)
        if not owner:
            raise RuntimeError("Proxy chưa chạy. Hãy bấm kết nối trong Din Desk.")
        exe = Path(psutil.Process(owner).exe()).resolve()
        if exe.name.lower() != "muse-api.exe" or not exe.is_relative_to((root / "runtime").resolve()):
            raise RuntimeError("Cổng này không thuộc Din Desk. Đã chặn kết nối.")
        return cls(model, port, key)


class DinConfig(Config):
    """Use the Responses wire format with a pinned local endpoint."""
    def __init__(self, connection, **kwargs):
        super().__init__(provider="openai:" + connection.model, **kwargs)
        self.connection = connection

    def api_key(self, vendor):
        return self.connection.key if vendor == "openai" else None

    def base_url(self, vendor):
        if vendor != "openai":
            raise ValueError("Din Desk chỉ dùng Responses API.")
        return self.connection.url


async def check_vision(connection):
    # No microphone, user files or real screen. The answer isn't in the prompt.
    code = str(1000 + secrets.randbelow(9000))
    image = Image.new("RGB", (420, 160), "white")
    ImageDraw.Draw(image).text((210, 80), code, fill="black", anchor="mm",
                               font=ImageFont.truetype("arial.ttf", 104))
    data = BytesIO()
    image.save(data, format="JPEG")
    frame = Frame(data.getvalue(), image.width, image.height, 0)
    cfg = DinConfig(connection)
    model = get_provider(cfg.provider, cfg)
    messages = [Message("system", "Read the image. Reply only with the four digits."),
                Message("user", "What number is shown?")]
    answer = "".join([part async for part in model.stream(messages, images=[frame], max_tokens=64)])
    if code not in answer:
        raise RuntimeError("Có phản hồi nhưng chưa đọc đúng ảnh. Thử đổi model trong Din Desk.")
    return f"✓ {connection.model} đọc đúng ảnh thử qua Responses SSE."
