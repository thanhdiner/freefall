"""Windows voice panel. All Tk work stays on the GUI thread."""
import asyncio
import ctypes
import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import Image, ImageDraw
import pystray

from dindesk import DinDesk, check_vision
from live_windows import BACKENDS, LiveSettings, Playback
from desktop_session import conversation
from engine import MODES, validate
from voice import listen, MANUAL_OFF, recognizer, microphones, test_level

BG, FG, MUTED, GREEN = "#111920", "#f2f6fa", "#aabdc9", "#73ebc3"


class Panel:
    def __init__(self, root):
        self.root = root
        root.title("Freefall  •  Live Control  •  V5")
        root.configure(bg=BG, padx=24, pady=18)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.quit)
        self.events = queue.Queue()
        self.latest_level = 0.0
        self.actions = []
        self.session_mode = None
        self.running = self.closing = self.down = False
        self.status = tk.StringVar(value="Mic tắt")
        self.heard = tk.StringVar(value="Bấm “Thử nói 5 giây” để xem lời nói ở đây.")
        self.preview = tk.StringVar(value="Nói một câu để bắt đầu")
        self.answer = tk.StringVar()
        self.mode = tk.StringVar(value="Live")
        self.key = tk.StringVar(value=os.environ.get("DEEPSEEK_API_KEY", ""))
        self.target = tk.StringVar(value="notepad")
        self.info = tk.StringVar()
        self.release = MANUAL_OFF

        def label(text="", color=FG, size=10, var=None):
            w = tk.Label(root, text=text, textvariable=var, bg=BG, fg=color,
                         font=("Segoe UI", size), wraplength=405, justify="left", anchor="w")
            w.pack(fill="x", pady=3)
            return w

        def button(text, action):
            return tk.Button(root, text=text, command=action, bg=GREEN, fg=BG,
                             font=("Segoe UI Semibold", 11), relief="flat", pady=8, cursor="hand2")

        label("Freefall   /   Windows", GREEN, 16)
        label(var=self.status, size=13)
        label("Bật mic một lần. Nhấn Dừng hoặc Esc hai lần để kết thúc phiên.", MUTED)
        label("Micrô đầu vào", MUTED)
        try:
            self.devices = microphones()
        except Exception as error:
            self.devices = {"Mặc định của Windows": None}
            self.answer.set(str(error))
        self.mic = ttk.Combobox(root, values=list(self.devices), state="readonly")
        self.mic.current(0)
        self.mic.pack(fill="x")
        row = tk.Frame(root, bg=BG)
        row.pack(fill="x", pady=5)
        self.test_button = ttk.Button(row, text="Thử nói 5 giây", command=lambda: self.switch(test=True))
        self.test_button.pack(side="left")
        self.level = ttk.Progressbar(row, maximum=100)
        self.level.pack(side="left", padx=10, expand=True, fill="x")
        label(var=self.heard, size=11)
        label("Chế độ", MUTED)
        self.selector = ttk.Combobox(root, values=MODES, textvariable=self.mode, state="readonly", width=50)
        self.selector.pack(fill="x")
        self.selector.bind("<<ComboboxSelected>>", self.describe)
        label(var=self.info, color=GREEN)
        self.target_label = label("Ứng dụng đích   ·   tên tiến trình không có .exe", MUTED)
        self.app = ttk.Entry(root, textvariable=self.target)
        row = self.provider_row = tk.Frame(root, bg=BG)
        row.pack(fill="x", pady=(8, 2))
        tk.Label(row, text="AI", bg=BG, fg=MUTED).pack(side="left")
        self.provider = ttk.Combobox(row, values=("Din Desk", "DeepSeek"), state="readonly", width=20)
        self.provider.current(0)
        self.provider.pack(side="left", padx=8)
        self.provider.bind("<<ComboboxSelected>>", self.describe)
        self.check = ttk.Button(row, text="Thử ảnh qua Din Desk", command=self.probe)
        self.check.pack(side="right")
        self.connection = tk.StringVar()
        label(var=self.connection, color=MUTED)
        self.checking = False
        self.secret = ttk.Entry(root, textvariable=self.key, show="•")
        self.live_keys = {name: tk.StringVar(value=os.environ.get(spec.env) or
                          (os.environ.get("GOOGLE_API_KEY", "") if spec.vendor == "gemini" else ""))
                          for name, spec in BACKENDS.items()}
        self.live_models = {name: tk.StringVar(value=spec.model) for name, spec in BACKENDS.items()}
        self.live_name = next((k for k,v in self.live_keys.items() if v.get()), "Gemini Live")
        self.normal_name = "Din Desk"
        self.live_row = tk.Frame(root, bg=BG)
        tk.Label(self.live_row, text="Model", bg=BG, fg=MUTED).pack(side="left")
        self.model_field = ttk.Entry(self.live_row, width=27)
        self.model_field.pack(side="left", padx=6, expand=True, fill="x")
        self.speak = tk.BooleanVar(value=True)
        self.playback = None
        self.speak.trace_add("write", self.update_speaker)
        self.speaker = ttk.Checkbutton(self.live_row, text="AI nói", variable=self.speak)
        self.speaker.pack(side="right")

        self.automatic = tk.BooleanVar(value=True)
        self.auto_box = ttk.Checkbutton(root, text="Toàn quyền trong phiên • Không hỏi lại kể cả gửi, xóa hoặc đóng app",
                                        variable=self.automatic)
        self.toggle = button("Bật mic rảnh tay", self.switch)
        self.toggle.pack(fill="x", pady=(15, 3))
        self.describe()
        self.ptt = tk.BooleanVar(value=False)
        tk.Checkbutton(root, text="Giữ Ctrl + Space cho một câu (ngoài Desktop và Live)", variable=self.ptt,
                       bg=BG, fg=MUTED, activebackground=BG, activeforeground=FG,
                       selectcolor=BG, font=("Segoe UI", 10)).pack(anchor="w")
        label(var=self.answer, color=MUTED)
        self.control = tk.StringVar()
        label(var=self.control, color=GREEN)
        tk.Button(root, text="Thu gọn xuống khay hệ thống", command=self.hide, bg=BG, fg=GREEN,
                  relief="flat", cursor="hand2").pack()
        self.bar = tk.Toplevel(root)
        self.bar.title("Freefall • Mic")
        self.bar.withdraw()
        self.bar.overrideredirect(True)
        self.bar.attributes("-topmost", True)
        self.bar.configure(bg=BG, highlightthickness=1, highlightbackground="#37515b")
        self.bar.geometry(f"490x192+{(root.winfo_screenwidth()-490)//2}+24")
        top = tk.Frame(self.bar, bg=BG)
        top.pack(fill="x", padx=12, pady=(8, 4))
        tk.Button(top, text="Dừng", command=self.cancel, relief="flat", padx=12,
                  bg="#74384a", fg=FG).pack(side="right")
        self.voice_toggle = tk.Checkbutton(top, text="AI nói", variable=self.speak, bg=BG, fg=GREEN,
                                           activebackground=BG, activeforeground=FG, selectcolor=BG,
                                           font=("Segoe UI Semibold", 10), cursor="hand2")
        tk.Button(top, textvariable=self.status, command=self.show, bg=BG, fg=GREEN,
                  width=1, relief="flat", anchor="w", font=("Segoe UI Semibold", 11)).pack(side="left", expand=True, fill="x")
        self.meter = tk.Canvas(self.bar, bg="#283945", height=5, highlightthickness=0)
        self.meter.pack(fill="x", padx=16, pady=(0, 5))
        self.fill = self.meter.create_rectangle(0, 0, 0, 5, fill=GREEN, width=0)
        self.caption = tk.StringVar()
        self.caption_label = tk.Label(self.bar, textvariable=self.caption, bg=BG, fg=FG, font=("Segoe UI Semibold", 11),
                 anchor="w", justify="left", height=2, wraplength=454)
        self.caption_label.pack(fill="x", padx=16)
        self.receipt = tk.Label(self.bar, textvariable=self.preview, bg=BG, fg=MUTED,
                                font=("Segoe UI", 10), anchor="w", justify="left", wraplength=454)
        tk.Label(self.bar, textvariable=self.control, bg=BG, fg=GREEN,
                 font=("Segoe UI Semibold", 10), anchor="w").pack(side="bottom", fill="x", padx=16, pady=6)
        self.receipt.pack(fill="x", padx=16)
        self.caption_label.bind("<Button-1>", lambda _: self.show())
        img = Image.new("RGB", (64, 64), BG)
        ImageDraw.Draw(img).polygon([(10, 10), (56, 10), (30, 55)], fill=GREEN)
        self.tray = pystray.Icon("FreefallVoice", img, "Freefall", pystray.Menu(
            pystray.MenuItem("Mở Freefall", lambda: self.emit("show"), default=True),
            pystray.MenuItem("Dừng", lambda: self.emit("stop")),
            pystray.MenuItem("Thoát", lambda: self.emit("quit"))))
        self.tray.run_detached()
        root.update_idletasks()
        root.geometry("")
        root.update_idletasks()
        root.geometry(f"+{max(0,(root.winfo_screenwidth()-root.winfo_reqwidth())//2)}+{max(0,(root.winfo_screenheight()-root.winfo_reqheight())//2-22)}")
        root.attributes("-topmost", True)
        root.after(3500, lambda: root.attributes("-topmost", False))
        self.warmed = False
        root.after(60, self.poll)

    def warmup(self):
        try:
            recognizer()
        except Exception as exc:
            self.emit("error", str(exc))

    def probe(self):
        if self.checking or self.running:
            return
        self.checking = True
        for widget in (self.check, self.provider, self.test_button, self.toggle, self.selector):
            widget.configure(state="disabled")
        self.connection.set("Đang gửi ảnh số mẫu, không chụp màn hình…")

        def work():
            conn = None
            try:
                conn = DinDesk.connect()
                result = asyncio.run(asyncio.wait_for(check_vision(conn), timeout=60))
            except Exception as exc:
                result = str(exc) or "Din Desk không phản hồi trong 60 giây."
                if conn:
                    result = result.replace(conn.key, "***")
            self.emit("checked", result[:150])
        threading.Thread(target=work, daemon=True).start()

    def describe(self, *_):
        demo = self.mode.get() == "Demo"
        live = self.mode.get() == "Live"
        if self.provider.get() in BACKENDS:
            self.live_name = self.provider.get()
        else:
            self.normal_name = self.provider.get()
        self.provider.configure(values=tuple(BACKENDS) if live else ("Din Desk", "DeepSeek"))
        self.provider.set(self.live_name if live else self.normal_name)
        self.live_row.pack_forget()
        self.secret.pack_forget()
        self.secret.configure(textvariable=self.key)
        self.check.configure(text="Thử ảnh qua Din Desk", command=self.probe)
        if live:
            backend = BACKENDS[self.live_name]
            self.secret.configure(textvariable=self.live_keys[self.live_name])
            self.model_field.configure(textvariable=self.live_models[self.live_name], state="normal")
            self.speaker.configure(state="normal")
            self.live_row.pack(fill="x", before=self.toggle, pady=(3, 2))
            self.secret.pack(fill="x", before=self.toggle)
            self.connection.set(f"API key {self.live_name} • {backend.env}")
            self.check.configure(text="Thử Live offline", command=lambda: self.switch(simulate=True), state="normal")
        elif self.provider.get() == "Din Desk":
            self.secret.pack_forget()
            self.check.configure(state="normal")
            try:
                conn = DinDesk.connect()
                self.connection.set(f"{conn.model}   ·   {conn.url}   ·   Tự lấy key")
            except Exception as exc:
                self.connection.set(str(exc)[:110])
        else:
            self.secret.pack(fill="x", before=self.toggle)
            self.check.configure(state="disabled")
            self.connection.set("DeepSeek Flash   ·   API key chỉ giữ trong bộ nhớ")
        if self.mode.get() in ("Desktop", "Live", "Demo"):
            self.target_label.pack_forget()
            self.app.pack_forget()
        else:
            self.target_label.pack(fill="x", pady=3, before=self.provider_row)
            self.app.pack(fill="x", before=self.provider_row)
        self.auto_box.pack_forget()
        if self.mode.get() in ("Desktop", "Live"):
            self.auto_box.configure(state="normal")
            self.auto_box.pack(before=self.toggle, anchor="w", pady=(4, 0))
        self.toggle.configure(text={"Desktop":"Bắt đầu phiên Desktop","Live":"Bắt đầu Live"}.get(self.mode.get(),"Bật mic rảnh tay"))
        self.info.set({
            "Live": "Bắt đầu sẽ truyền mic và màn hình liên tục tới AI, có thể tốn phí. Giọng gần mic cũng có thể ra lệnh. Esc hai lần để dừng.",
            "Desktop": "AI nhận ảnh màn hình và lời đã nhận dạng khi có lệnh. Giọng gần mic cũng có thể ra lệnh. Esc hai lần để dừng.",
            "Demo": "Thử nhận giọng nói. Phản hồi mẫu, không chụp màn hình, không gọi API.",
            "Dry-run": "AI xem màn hình và lập kế hoạch. Không thao tác. Để trống ứng dụng nếu muốn chia sẻ cả màn hình.",
            "Background": "Thao tác thật trong ứng dụng đã chọn. Xác nhận từng câu.",
            "Drive": "Thao tác chuột và bàn phím thật. Windows hỏi quyền cho từng câu.",
        }[self.mode.get()])
        for entry in (self.app, self.secret):
            entry.configure(state="disabled" if demo else "normal")

    def emit(self, kind, value=""):
        # The meter is a snapshot. Never enqueue one GUI operation per audio block.
        if kind == "level":
            self.latest_level = value
            return
        self.events.put((kind, value))

    def update_speaker(self, *_):
        if self.playback is not None:
            self.playback.set_enabled(self.speak.get())

    def protect_capture(self, enabled):
        for window in (self.root, self.bar):
            hwnd = ctypes.windll.user32.GetAncestor(window.winfo_id(), 2)
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11 if enabled else 0)

    def switch(self, manual=False, test=False, simulate=False):
        if self.checking:
            return
        if self.running:
            self.cancel()
            return
        mode, target, key = self.mode.get(), self.target.get().strip().removesuffix(".exe"), self.key.get().strip()
        if test:
            mode = "Demo"
        if mode in ("Desktop", "Live"):
            target = ""
        device = self.devices[self.mic.get()]
        try:
            if mode == "Live":
                key = LiveSettings(self.live_name, self.live_models[self.live_name].get().strip(),
                                   "" if simulate else self.live_keys[self.live_name].get().strip(),
                                   device, speak=not simulate,
                                   overlay=ctypes.windll.user32.GetAncestor(self.bar.winfo_id(), 2),
                                   playback=Playback(self.speak.get()) if not simulate else None)
                if not simulate:
                    key.validate()
            elif mode == "Demo":
                key = ""
            elif self.provider.get() == "Din Desk":
                key = DinDesk.connect()
            validate(mode, target, key)
        except Exception as error:
            messagebox.showwarning("Freefall", str(error))
            return
        if mode not in ("Desktop", "Live", "Demo"):
            scope = target or "toàn màn hình"
            destination = f"Din Desk ({key.model})" if isinstance(key, DinDesk) else "DeepSeek"
            prompt = (f"{mode} • {destination} nhận ảnh và nội dung giao diện ({scope}) cùng câu lệnh. "
                      "Âm thanh được xử lý trên máy. Mọi giọng nói gần mic đều có thể tạo yêu cầu. "
                      "Nhấn Esc hai lần để dừng tác vụ. Bật mic?")
            if not messagebox.askyesno("Freefall", prompt, default="no"):
                return
        self.session_mode = mode
        automatic = mode in ("Live", "Desktop") and not simulate and self.automatic.get()
        self.auto_box.configure(state="disabled")
        self.playback = key.playback if mode == "Live" else None
        if self.playback is not None:
            self.voice_toggle.pack(side="right", padx=6)
        else:
            self.voice_toggle.pack_forget()
        self.speaker.configure(state="normal" if self.playback is not None else "disabled")
        self.control.set("Mô phỏng • Không điều khiển máy" if simulate else "")
        self.protect_capture(mode != "Demo" and not simulate)
        self.running = True
        self.stop = threading.Event()
        self.release = threading.Event() if manual and mode != "Desktop" else MANUAL_OFF
        self.toggle.configure(text="Dừng và tắt mic")
        for entry in (self.selector, self.app, self.secret, self.mic, self.test_button, self.provider, self.check, self.model_field):
            entry.configure(state="disabled")
        self.actions.clear()
        self.answer.set("")
        self.heard.set("Chưa nhận câu nào.")
        self.caption.set("Nói một câu để xem nội dung ở đây")
        self.receipt.configure(fg=MUTED)
        self.preview.set("Demo   ·   Phản hồi mẫu" if mode == "Demo" else f"{mode}   ·   {target or 'Toàn màn hình'}")
        self.status.set("Chuẩn bị mic…")
        if simulate:
            self.status.set("Đang thử Live offline…")
            self.heard.set("Mô phỏng mic và màn hình • Không gửi dữ liệu")
        elif test:
            self.status.set("Nói thử trong 5 giây   •   Chỉ hiện chữ")
        else:
            self.hide()

        def work():
            try:
                if mode == "Live":
                    asyncio.run(conversation(key, self.stop, self.emit, None, offline=simulate, automatic=automatic))
                elif test:
                    test_level(device, self.stop, self.emit)
                else:
                    listen((mode, target, key), self.stop, self.release, self.emit, device, automatic=automatic)
            except Exception as error:
                message = str(error) or type(error).__name__
                secret = key.key if isinstance(key, (DinDesk, LiveSettings)) else key
                self.emit("error", message.replace(secret, "***") if secret else message)
            finally:
                self.emit("idle")
        threading.Thread(target=work, daemon=True).start()

    def hide(self):
        self.root.withdraw()
        if self.running:
            self.bar.deiconify()

    def show(self):
        self.bar.withdraw()
        self.root.deiconify()
        self.root.lift()

    def cancel(self):
        if self.running:
            self.stop.set()
            self.status.set("Đang dừng…")

    def quit(self):
        if self.running:
            self.closing = True
            self.cancel()
        else:
            self.tray.stop()
            self.root.destroy()

    def poll(self):
        if self.running:
            value = self.latest_level
            self.level.configure(value=value)
            self.meter.coords(self.fill, 0, 0, self.meter.winfo_width() * value / 100, 5)
        # Bound each batch so Tk can paint and process Stop even under load.
        for _ in range(16):
            try:
                kind, msg = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "checked":
                self.checking = False
                self.provider.configure(state="readonly")
                self.selector.configure(state="readonly")
                for widget in (self.check, self.test_button, self.toggle):
                    widget.configure(state="normal")
                self.connection.set(msg)
            elif kind == "speaker_error":
                self.speak.set(False)
                self.control.set(msg)
            elif kind == "control":
                self.control.set(msg)
            elif kind == "live_text":
                self.heard.set("Bạn   •   " + msg[-180:])
                self.caption.set("… " + msg[-72:])
            elif kind == "live_reply":
                self.answer.set(msg[-420:])
                self.preview.set(msg[-85:])
                self.receipt.configure(fg=GREEN)
            elif kind == "partial":
                self.heard.set("Đang nghe   •   " + msg[-150:])
                self.caption.set("… " + msg[-72:])
                self.preview.set("Phụ đề tạm   ·   Chưa gửi lệnh")
                self.receipt.configure(fg=MUTED)
            elif kind == "meter_result":
                self.answer.set(msg)
            elif kind == "missed":
                self.heard.set(msg)
                self.answer.set("")
                self.caption.set(msg)
                self.preview.set("Thử nói lại gần mic hơn.")
                self.receipt.configure(fg="#ffcf84")
            elif kind == "status":
                self.status.set(msg)
            elif kind == "action":
                self.actions.append(msg)
                self.status.set(msg + "   •   Esc × 2 để dừng")
                self.preview.set(" → ".join(self.actions[-3:]))
            elif kind == "heard":
                self.actions.clear()
                self.heard.set("Đã nghe   •   " + msg[:320])
                self.caption.set("✓  Đã nghe   “" + (msg if len(msg) <= 78 else msg[:75] + "…") + "”")
                self.receipt.configure(fg=GREEN)
                self.preview.set("Đã nhận dạng giọng nói")
                self.answer.set("")
            elif kind in ("answer", "error"):
                spoken = [line[5:] for line in msg.splitlines() if line.startswith("say: ")]
                result = " ".join(spoken) if spoken and "ok=false" not in msg else msg
                if self.mode.get() == "Demo" and kind == "answer" and "ok=true" in msg:
                    result = "✓  Brain đã nhận lệnh   ·   Demo, không thao tác thật."
                if self.actions and kind == "answer":
                    result = " → ".join(self.actions[-3:]) + "  •  " + result
                self.answer.set(result[-420:])
                self.receipt.configure(fg="#ffcf84" if kind == "error" or "ok=false" in result else GREEN)
                self.preview.set(" ".join(result.split())[:90])
            elif kind == "show":
                self.show()
            elif kind == "stop":
                self.cancel()
            elif kind == "quit":
                self.quit()
                if not self.running:
                    return
            elif kind == "idle":
                self.running = False
                self.playback = None
                self.control.set("")
                if self.closing:
                    self.quit()
                    return
                self.protect_capture(False)
                self.mic.configure(state="readonly")
                self.test_button.configure(state="normal")
                self.latest_level = 0.0
                self.level.configure(value=0)
                self.meter.coords(self.fill, 0, 0, 0, 5)
                self.selector.configure(state="readonly")
                self.provider.configure(state="readonly")
                self.describe()

                self.status.set("Phiên đã kết thúc • Mic tắt" if self.session_mode in ("Desktop", "Live") else "Mic tắt")
                self.show()
        key = ctypes.windll.user32.GetAsyncKeyState
        down = self.ptt.get() and bool(key(0x11) & key(0x20) & 0x8000)
        if self.ptt.get() and not self.warmed:
            self.warmed = True
            threading.Thread(target=self.warmup, daemon=True).start()
        if down and not self.down and not self.running and self.mode.get() not in ("Desktop", "Live") and recognizer.cache_info().currsize:
            self.switch(manual=True)
        if not down and self.release is not MANUAL_OFF:
            self.release.set()
        self.down = down
        self.root.after(60, self.poll)


if __name__ == "__main__":
    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    Panel(root)
    root.mainloop()
