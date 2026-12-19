"""Offline Windows tests. Do not open a microphone or access the real desktop."""
import asyncio
import threading
import time
import unittest
from unittest.mock import patch
import wave

import engine
from dindesk import DinConfig, DinDesk
from freefall.providers import get_provider
import voice


class DesktopTests(unittest.TestCase):
    def test_automatic_voice_session_does_not_prompt_or_override_denials(self):
        from unittest.mock import AsyncMock
        from freefall.commands import parse_line
        from freefall.config import Config
        from freefall.server.dispatch import WireGate
        from freefall.server.session import Session
        from freefall.safety.gate import Verdict

        async def check():
            s = Session(Config(decider="local", confirmations=False))
            s.platform, s.mode, s.consent = "windows", "drive", True
            s.windows_automatic = True
            s.cmd_id, s.emit = "c_1", AsyncMock()
            gate = WireGate(s, None)
            gate.confirm = AsyncMock(return_value=False)
            for line in ("press enter", "press ctrl+enter", "press alt+f4", 'type "xin chào"'):
                self.assertEqual((await gate.check(parse_line(line))).action, "allow")
            self.assertEqual((await gate.finalize(parse_line("press enter"), Verdict("deny"))).action, "deny")
            gate.confirm.assert_not_awaited()
            s.windows_automatic = False
            self.assertEqual((await gate.check(parse_line("press alt+f4"))).action, "deny")
        asyncio.run(check())

    def test_local_button_before_vision_and_ambiguous_match(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from live_windows import WindowsGrounder
        locate, model = AsyncMock(), AsyncMock()
        grounder = WindowsGrounder(model, None, lambda *_: None, locate)
        frame = SimpleNamespace(width=1280, height=720)
        locate.return_value = "1440 540 1920 1080"
        self.assertEqual(asyncio.run(grounder.locate("nút Tìm kiếm", frame)), (960, 360))
        locate.assert_awaited_once_with("button", "Tìm kiếm")
        locate.return_value = "ambiguous"
        self.assertIsNone(asyncio.run(grounder.locate("Search button", frame)))
        model.locate.assert_not_called()
        locate.return_value = "miss"
        model.locate.return_value = (200, 300)
        self.assertEqual(asyncio.run(grounder.locate("blue icon", frame)), (200, 300))

    def test_live_click_uses_original_frame_and_fresh_target(self):
        from io import BytesIO
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from PIL import Image, ImageDraw
        from freefall.config import Config
        from freefall.server.session import Session
        from freefall.types import Frame
        from live_windows import verify_points

        async def run():
            session = Session(Config(decider="local", live_provider="fake:fixture", grounder=""))
            session.platform = "windows"
            session.live_act = AsyncMock(return_value=["click 50 40 (ok)"])
            def capture(button, clock):
                image = Image.new("RGB", (200, 120), "white")
                draw = ImageDraw.Draw(image)
                draw.rectangle((button - 8, 34, button + 8, 46), fill="black")
                draw.text((155, 85), str(clock), fill="black")
                buf = BytesIO()
                image.save(buf, "JPEG")
                session.ring.push(Frame(buf.getvalue(), 200, 120, session.clock.now(), meta={"captured": clock}))
            capture(50, 1)
            await session.live_start()
            try:
                agent = session.live
                agent.resolver.grounder = SimpleNamespace(name="stub", locate=AsyncMock(return_value=(50, 40)))
                child = SimpleNamespace(stdin=SimpleNamespace(write=lambda _: None, drain=AsyncMock()))
                bridge = SimpleNamespace(can_refresh=True)
                agent.verify_points = lambda pts: verify_points(session, child, bridge, pts)
                ref = (await agent.tool_find("Search"))["ref"]
                child.stdin.drain.side_effect = lambda: capture(50, 2)
                self.assertTrue((await agent.tool_act([f"click @{ref}"]))["ok"])
                child.stdin.drain.side_effect = lambda: capture(100, 3)
                self.assertIn("stale_target", (await agent.tool_act([f"click @{ref}"]))["error"])
                self.assertFalse((await agent.tool_act(["click 61 40"]))["ok"])
                session.live_act.assert_awaited_once_with(["click 50 40"])
                agent.resolver.grounder.locate.side_effect = [(100, 40), (150, 40)]
                child.stdin.drain.side_effect = lambda: capture(150, 4)
                self.assertTrue((await agent.tool_act(['click @"Search"']))["ok"])
                session.live_act.assert_awaited_with(["click 150 40"])
                self.assertEqual(session.live_act.await_count, 2)
            finally:
                await session.live_stop()
        asyncio.run(run())

    def test_overlay_moves_away_from_scaled_click(self):
        from types import SimpleNamespace
        from live_windows import clear_overlay
        with patch("win32gui.IsWindowVisible", return_value=True), \
                patch("win32api.GetSystemMetrics", side_effect=[1920, 1080]), \
                patch("win32gui.GetWindowRect", side_effect=[(700, 24, 1190, 216), (700, 824, 1190, 1016)]), \
                patch("win32gui.SetWindowPos") as move:
            self.assertTrue(clear_overlay(42, SimpleNamespace(width=1280, height=720), [SimpleNamespace(x=640, y=65)]))
        self.assertEqual(move.call_args.args[:4], (42, 0, 700, 824))

    def test_windows_confirm_only_skip_verified_low_risk_fields(self):
        from unittest.mock import AsyncMock
        from freefall.commands import parse_line
        from freefall.config import Config
        from freefall.server.dispatch import WireGate
        from freefall.server.session import Session

        async def check():
            session = Session(Config(decider="local"))
            session.platform, session.mode, session.consent = "windows", "drive", True
            session.windows_focus = AsyncMock()
            session.cmd_id = "c_1"
            session.emit = AsyncMock()
            gate = WireGate(session, None)
            gate.confirm = AsyncMock(return_value=False)
            for line, field, previous, expected in [
                ('type "xin chào"', "editor", "", "allow"),
                ('type "xin chào"', "search", "", "allow"),
                ('type "xin chào"', "unknown", "", "deny"),
                ("press enter", "address", "youtube.com", "allow"),
                ("press enter", "address", "custom:action", "deny"),
                ("press enter", "editor", "", "allow"),
                ("press enter", "start", "Notepad", "allow"),
                ("press enter", "start", "unknown app", "deny"),
                ("press enter", "search", "hello", "deny"),
                ("press enter", "unknown", "", "deny"),
                ("press ctrl+enter", "editor", "", "deny"),
                ("press alt+f4", "address", "", "deny"),
            ]:
                gate.typed_line = previous
                session.windows_focus.return_value = field
                gate.confirm.reset_mock()
                verdict = await gate.check(parse_line(line))
                self.assertEqual(verdict.action, expected, (line, field))
                self.assertEqual(gate.confirm.await_count, int(expected == "deny"))
            gate.confirm = gate.ask
            session.request = AsyncMock(return_value=False)
            session.label = AsyncMock()
            for field, message in [("search", "Trang web"), ("unknown", "Chưa xác định"),
                                   ("timeout", "Windows chưa trả về"), ("start", "ứng dụng")]:
                session.windows_focus.return_value = field
                gate.typed_line = "private-test-input"
                verdict = await gate.check(parse_line("press enter"))
                self.assertEqual(verdict.action, "deny")
                summary = session.request.await_args.kwargs["summary"]
                self.assertIn(message, summary)
                self.assertNotIn("private-test-input", summary)
        asyncio.run(check())

    def test_dindesk_pins_proxy_and_keeps_keys_separate(self):
        for name in ("muse", "gemini"):
            link = DinDesk(name, 3010, "proxy-secret")
            self.assertNotIn("proxy-secret", repr(link))
            cfg = DinConfig(link)
            with patch.dict("os.environ", {"FREEFALL_OPENAI_BASE_URL": "https://example.com"}):
                model = get_provider(cfg.provider, cfg)
            self.assertEqual(model.base_url, "http://127.0.0.1:3010/v1")
            self.assertEqual(model.model, name)
            self.assertEqual(model.api_key, "proxy-secret")
            self.assertIsNone(cfg.api_key("deepseek"))

    def test_changed_proxy_needs_new_consent(self):
        link = DinDesk("muse", 3000, "old-key")
        with patch.object(DinDesk, "connect", return_value=DinDesk("gemini", 3000, "new-key")), \
                self.assertRaisesRegex(RuntimeError, "đã đổi"):
            asyncio.run(engine.run_task("test", "Dry-run", "", link, threading.Event(), print))

    def test_vietnamese_voice_and_planner(self):
        from freefall.audio.stt import language_name
        from freefall.brain.prompt import system_prompt
        from freefall.live.fake import FakeLiveBackend
        from freefall.server.session import Session
        from freefall.config import Config
        self.assertEqual(language_name("vi-VN"), "Vietnamese")
        self.assertIn("Vietnamese", system_prompt(platform="windows", language="vi"))
        async def check():
            session = Session(Config(stt_language="vi", live_provider="fake:fixture",
                                     grounder="", decider="local"))
            session.platform = "windows"
            backend = FakeLiveBackend()
            with patch("freefall.live.make_backend", return_value=backend):
                await session.live_start()
                try:
                    self.assertIn("Vietnamese", backend.system)
                    self.assertIn("vi-VN", backend.system)
                finally:
                    await session.live_stop()
        asyncio.run(check())

    def test_live_without_key_or_cross_provider_key(self):
        from live_windows import BACKENDS, LiveSettings
        from freefall.live import make_backend
        for name, spec in BACKENDS.items():
            with self.assertRaises(ValueError):
                LiveSettings(name, spec.model, "").validate()
            link = LiveSettings(name, spec.model, "private-test-key")
            self.assertNotIn(link.key, repr(link))
            label, config = link.config({})
            self.assertEqual(label, "live-" + spec.vendor)
            self.assertIsNone(config.api_key("deepseek"))
            self.assertIsNotNone(make_backend(config.live_provider, config))

    def test_offline_live_never_opens_real_audio(self):
        from live_windows import LiveSettings
        from desktop_session import conversation
        events = []
        async def run():
            await asyncio.wait_for(conversation(LiveSettings("test", "", ""), threading.Event(),
                lambda *e: events.append(e), None, offline=True), 8)
        with patch("live_windows.input_stream") as mic, patch("sounddevice.RawOutputStream") as speaker:
            asyncio.run(run())
        mic.assert_not_called()
        speaker.assert_not_called()
        self.assertTrue(any("✓ Live offline" in msg for kind, msg in events if kind == "answer"))

    def test_live_audio_screen_and_tool_with_stubbed_devices(self):
        from freefall.live.fake import FakeLiveBackend
        from live_windows import LiveSettings
        from desktop_session import conversation
        stop = threading.Event()
        events = []
        voice_api = FakeLiveBackend(script=[[
            ("windows_action", {"action": "start_menu"}),
            ("windows_action", {"action": "type", "value": "Notepad"}),
            ("act", {"lines": ["press ctrl+l"]}),
            ("windows_action", {"action": "click", "value": "Search"}),
            ("say", {"text": "xin chào"}),
        ]])
        spawn = asyncio.create_subprocess_exec
        async def isolated(exe, mode, url, provider, **kwargs):
            self.assertEqual(provider, "live-gemini")
            return await spawn(exe, mode, url, "offline-live", **kwargs)
        def read(n):
            time.sleep(.03)
            nonlocal blocks
            blocks += 1
            if blocks >= 55:
                stop.set()
            return (bytes([0, 22]) if 4 < blocks < 16 else bytes(2)) * n, False
        blocks = 0
        async def run():
            await asyncio.wait_for(conversation(
                LiveSettings("Gemini Live", "test", "test-key", device=9, speak=False),
                stop, lambda *e: events.append(e), None), 8)
        with patch("asyncio.create_subprocess_exec", isolated), patch("freefall.live.make_backend", return_value=voice_api), \
                patch("live_windows.input_stream") as mic, patch("voice.transcribe") as whisper, \
                patch("live_windows.ProviderGrounder.locate", return_value=(120, 80)):
            mic.return_value.__enter__.return_value.read.side_effect = read
            asyncio.run(run())
        whisper.assert_not_called()
        mic.assert_called_once_with(9)
        self.assertGreater(voice_api.frames_sent, 0)
        self.assertIn(("answer", "xin chào"), events)
        self.assertIn(("heard", "(utterance 1)"), events)
        self.assertEqual([msg for kind, msg in events if kind == "action"],
                         ["Nhấn phím", "Nhập văn bản", "Nhấn phím", "Nhấp chuột"])
        self.assertEqual(events.count(("control", "✓ Đã mô phỏng lệnh")), 4)
        self.assertTrue(all(result["ok"] for _, result in voice_api.results))

    def test_live_denial_hides_typed_text(self):
        from live_windows import LiveSocket
        events = []
        bridge = LiveSocket(None, lambda *e: events.append(e), None)
        bridge.control("act", None)
        bridge.control("act", {"ok": False, "error": 'type "secret" (denied: risk)'})
        self.assertIn("bị chặn", events[-1][1])
        self.assertNotIn("secret", str(events))

    def test_live_vision_fallback_only_on_error(self):
        from unittest.mock import AsyncMock
        from live_windows import WindowsGrounder
        primary, fallback = AsyncMock(), AsyncMock()
        resolver = WindowsGrounder(primary, fallback, lambda *_: None)
        primary.locate.return_value = None
        self.assertIsNone(asyncio.run(resolver.locate("Search", None)))
        fallback.locate.assert_not_called()
        primary.locate.side_effect = TimeoutError
        fallback.locate.return_value = (45, 55)
        self.assertEqual(asyncio.run(resolver.locate("Search", None)), (45, 55))

    def test_gemini_windows_call_formats(self):
        from unittest.mock import AsyncMock
        from freefall.live.gemini import GeminiLiveBackend
        async def run():
            api = GeminiLiveBackend(api_key="test")
            api.session = AsyncMock()
            call = {"name": "windows_action", "args": {"action": "start_menu"}, "id": "w1"}
            api.session.recv_message.side_effect = [
                {"toolCall": {"functionCalls": [call]}}, {"tool_call": {"function_calls": [call]}}]
            stream = api.events()
            for _ in range(2):
                event = await anext(stream)
                self.assertEqual((event.kind, event.name, event.args, event.call_id),
                                 ("tool_call", call["name"], call["args"], "w1"))
        asyncio.run(run())

    def test_live_mute_discards_queued_and_incoming_audio_but_keeps_captions(self):
        from live_windows import LiveSocket, Playback
        from freefall.server.session import HEADER
        events = []
        speaker = Playback(False)
        link = LiveSocket(None, lambda *e: events.append(e), speaker)
        block = bytearray(8)
        audio = HEADER.pack(3, 0, 1) + bytes([1, 2]) * 16

        async def run():
            await link.send(audio)
            self.assertFalse(speaker.pcm)
            speaker.set_enabled(True)
            await link.send(audio)
            speaker.set_enabled(False)
            await link.send(audio)
            await link.send('{"type":"live.transcript","data":{"role":"agent","text":"Đã mở"}}')
            self.assertIn(("live_reply", "Đã mở"), events)
            speaker.set_enabled(True)
            speaker.render(block, 4, None, None)
            self.assertEqual(block, bytes(8))
            await link.send(audio)
            speaker.render(block, 4, None, None)
            self.assertEqual(block, bytes([1, 2]) * 4)
        asyncio.run(run())

    def test_live_interruption_clears_playback(self):
        from live_windows import LiveSocket, Playback
        from freefall.server.session import HEADER
        speaker = Playback()
        link = LiveSocket(None, lambda *_: None, speaker)
        async def run():
            await link.send(HEADER.pack(3, 0, 1) + bytes([1, 2]) * 16)
            block = bytearray(8)
            speaker.render(block, 4, None, None)
            self.assertEqual(block, bytes([1, 2])*4)
            await link.send('{"type":"live.activity","data":{"interrupted":true}}')
            speaker.render(block, 4, None, None)
            self.assertEqual(block, bytes(8))
        asyncio.run(run())

    def test_desktop_two_utterances_one_client(self):
        from desktop_session import conversation
        events, replies = [], []
        def talk(send):
            replies.append(send("first"))
            replies.append(send("next"))
        spawn = asyncio.create_subprocess_exec
        with patch("asyncio.create_subprocess_exec", wraps=spawn) as child:
            async def run():
                await asyncio.wait_for(conversation(None, threading.Event(),
                    lambda *e: events.append(e), talk, offline=True), timeout=15)
            asyncio.run(run())
        self.assertEqual(child.await_count, 1)
        self.assertEqual(len(replies), 2)
        self.assertTrue(all("dry run" in reply for reply in replies))
        self.assertIn(("action", "Nhấp chuột"), events)

    def test_desktop_no_target_and_no_one_shot(self):
        engine.validate("Desktop", "", "test")
        with self.assertRaises(ValueError):
            engine.validate("Desktop", "notepad", "test")
        with self.assertRaises(ValueError):
            asyncio.run(engine.run_task("test", "Desktop", "", "test", threading.Event(), print))

    def test_real_modes_require_key_and_actions_require_target(self):
        for mode in engine.MODES[1:]:
            with self.assertRaises(ValueError):
                engine.validate(mode, "notepad", "")
        for mode in ("Drive", "Background"):
            with self.assertRaises(ValueError):
                engine.validate(mode, "", "test")
        engine.validate("Dry-run", "", "test")
        engine.validate("Demo", "", "")

    def test_mic_preview_recognizes_locally_without_dispatch(self):
        events = []
        with patch.object(voice, "input_stream") as mic, patch.object(voice, "run_task") as run, \
                patch.object(voice, "transcribe", return_value="xin chào"):
            mic.return_value.__enter__.return_value.read.return_value = (bytes([0, 16]) * 480, False)
            voice.test_level(9, threading.Event(), lambda *e: events.append(e))
        mic.assert_called_once_with(9)
        self.assertIn(("heard", "xin chào"), events)
        run.assert_not_called()

    def test_partial_precedes_final_and_is_not_dispatched(self):
        events = []
        with patch.object(voice, "transcribe", return_value="xin"), \
                voice.Captions(threading.Event(), lambda *e: events.append(e)) as captions:
            captions.update(bytes(voice.RATE * 2))
            captions.pending.result(timeout=2)
            captions.update(bytes(voice.RATE * 2))
        self.assertEqual(events, [("partial", "xin")])

    def test_meter_flood_cannot_delay_status_or_stop(self):
        import app
        panel = app.Panel.__new__(app.Panel)
        panel.events = app.queue.Queue()
        panel.emit("status", "listening")
        for i in range(100000):
            panel.emit("level", i % 100)
        panel.emit("stop")
        self.assertEqual(panel.latest_level, 99)
        self.assertEqual(panel.events.qsize(), 2)
        self.assertEqual(panel.events.get_nowait()[0], "status")
        self.assertEqual(panel.events.get_nowait()[0], "stop")

    def test_callback_copies_frames_and_limits_backlog(self):
        with patch("sounddevice.RawInputStream") as stream:
            mic = voice.Microphone(9)
            callback = stream.call_args.kwargs["callback"]
            status = type("Status", (), {"input_overflow": False})()
            data = bytearray(960)
            callback(data, 480, None, status)
            data[0] = 5
            self.assertEqual(mic.read(480), (bytes(960), False))
            for _ in range(51):
                callback(data, 480, None, status)
            self.assertTrue(mic.read(480)[1])

    def test_meter_distinguishes_signal_from_silence(self):
        self.assertEqual(voice.level(bytes(960)), 0)
        self.assertGreater(voice.level(bytes([0, 16]) * 480), 25)

    def test_unrecognized_audio_reports_miss_without_dispatch(self):
        events = []
        with patch.object(voice, "recognizer"), patch.object(voice, "record", return_value=b"pcm"), \
                patch.object(voice, "transcribe", return_value=""), patch.object(voice, "run_task") as run:
            voice.listen(("Demo", "", ""), threading.Event(), threading.Event(), lambda *e: events.append(e))
        run.assert_not_called()
        self.assertIn("missed", [kind for kind, _ in events])

    def test_no_speech_no_task(self):
        self.assertEqual(voice.end_of_sentence([bytes(960)] * 100, print), b"")

    def test_two_commands_then_voice_stop(self):
        stop = threading.Event()
        events = []
        with patch.object(voice, "recognizer"), patch.object(voice, "record", return_value=b"audio"), \
                patch.object(voice, "transcribe", side_effect=["đọc màn hình", "tìm nút", "Tắt mic."]), \
                patch.object(voice, "run_task", return_value="ok") as run:
            voice.listen(("Demo", "", ""), stop, voice.MANUAL_OFF, lambda *e: events.append(e))
        self.assertEqual(run.await_count, 2)
        self.assertEqual(events.count(("answer", "ok")), 2)

    def test_cancel_during_transcription(self):
        stop = threading.Event()
        def cancel(_):
            stop.set()
            return "không gửi"
        with patch.object(voice, "recognizer"), patch.object(voice, "record", return_value=b"pcm"), \
                patch.object(voice, "transcribe", side_effect=cancel), patch.object(voice, "run_task") as run:
            voice.listen(("Demo", "", ""), stop, voice.MANUAL_OFF, lambda *_: None)
        run.assert_not_called()

    def test_background_refusal_blocks_dispatch(self):
        with patch.object(voice, "recognizer"), patch.object(voice, "record", return_value=b"audio"), \
                patch.object(voice, "transcribe", return_value="viết thử"), \
                patch.object(voice.ctypes.windll.user32, "MessageBoxW", return_value=7), \
                patch.object(voice, "run_task") as run:
            voice.listen(("Background", "notepad", "test"), threading.Event(), voice.MANUAL_OFF,
                         lambda *_: None)
        run.assert_not_called()

    def test_voice_fixture_to_brain(self):
        with wave.open(str(engine.ROOT / "tests/fixtures/voice/en_open_type.wav")) as wav:
            blocks = list(iter(lambda: wav.readframes(480), b""))
        pcm = voice.end_of_sentence(blocks + [bytes(960)] * 30, print)
        text = voice.transcribe(pcm, "en")
        self.assertIn("hello", text.lower())
        reply = asyncio.run(engine.run_task(text, "Demo", "", "", threading.Event(), print))
        self.assertIn("ok=true", reply)
        self.assertIn("dry run", reply)


if __name__ == "__main__":
    unittest.main()
