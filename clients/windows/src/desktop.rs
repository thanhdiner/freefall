//! One foreground permission, one loopback connection, one voice conversation.
use std::io::{self, BufRead, Write};
use std::sync::mpsc::{self, TryRecvError};
use std::time::{Duration, Instant};

use freefall_client_core::protocol::{BrainEvent, Mode};
use freefall_client_core::transport::WsTransport;
use freefall_client_core::{Client, ClientConfig, fakes};

fn report(kind: &str, text: &str) {
    // Untrusted replies cannot inject a second control record.
    println!("{kind} {}", text.replace(['\r', '\n'], " "));
    let _ = io::stdout().flush();
}

#[cfg(windows)]
fn ask(text: &str) -> bool {
    use windows::Win32::UI::WindowsAndMessaging::{
        IDYES, MB_DEFBUTTON2, MB_ICONWARNING, MB_TOPMOST, MB_YESNO, MessageBoxW,
    };
    use windows::core::{HSTRING, w};
    // SAFETY: both UTF-16 strings live through the modal call.
    unsafe {
        MessageBoxW(
            None,
            &HSTRING::from(text),
            w!("Freefall • Desktop"),
            MB_YESNO | MB_DEFBUTTON2 | MB_ICONWARNING | MB_TOPMOST,
        ) == IDYES
    }
}

#[cfg(not(windows))]
fn ask(_: &str) -> bool {
    false
}

fn confirm(summary: &str) -> bool {
    report("STATUS", "Chờ xác nhận thao tác nhạy cảm");
    if summary.len() > 1500 || summary.contains('\0') {
        return false;
    }
    ask(&format!(
        "Chỉ cho phép thao tác sau một lần?\n\n{summary}\n\nChọn No nếu không chắc chắn."
    ))
}

// Return a category only. Never read field values or forward UI text to the model.
#[cfg(windows)]
fn focused_field() -> Option<&'static str> {
    use crate::win::probe;
    use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
    use windows::Win32::UI::Accessibility::{
        CUIAutomation, IUIAutomation, UIA_DocumentControlTypeId, UIA_EditControlTypeId,
    };
    use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;
    // SAFETY: the desktop thread has initialized COM. Only inspect the focused
    // control if it belongs to the foreground process. Fail closed on UIA errors.
    unsafe {
        let front = GetForegroundWindow();
        let pid = probe::pid_of(front);
        let path = probe::image_path(pid)?;
        let exe = std::path::Path::new(&path).file_name()?.to_str()?.to_ascii_lowercase();
        let uia: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).ok()?;
        let el = uia.GetFocusedElement().ok()?;
        if el.CurrentProcessId().ok()? as u32 != pid
            || el.CurrentIsPassword().ok()?.as_bool()
            || !el.CurrentIsEnabled().ok()?.as_bool()
            || el.CurrentIsOffscreen().ok()?.as_bool()
        {
            return None;
        }
        let role = el.CurrentControlType().ok()?;
        let kind = if role == UIA_EditControlTypeId {
            field_kind(
                &exe,
                &el.CurrentName().ok()?.to_string().to_lowercase(),
                &el.CurrentClassName().ok()?.to_string().to_lowercase(),
            )?
        } else if role == UIA_DocumentControlTypeId && exe == "notepad.exe" {
            "editor"
        } else {
            return None;
        };
        (el.CurrentHasKeyboardFocus().ok()?.as_bool() && front == GetForegroundWindow()).then_some(kind)
    }
}

#[cfg(any(windows, test))]
fn field_kind(exe: &str, name: &str, class: &str) -> Option<&'static str> {
    let browser = matches!(exe, "chrome.exe" | "msedge.exe" | "brave.exe" | "firefox.exe");
    let search = matches!(
        name,
        "search" | "search box" | "search field" | "tìm kiếm" | "hộp tìm kiếm"
    );
    if browser
        && matches!(class, "omniboxviewviews" | "omniboxview" | "locationbarview")
        && matches!(
            name,
            "address and search bar" | "address bar" | "thanh địa chỉ và tìm kiếm" | "thanh địa chỉ"
        )
    {
        Some("address")
    } else if browser && search {
        Some("search")
    } else if matches!(exe, "searchhost.exe" | "searchapp.exe" | "startmenuexperiencehost.exe")
        && (search || matches!(name, "type here to search" | "nhập vào đây để tìm kiếm"))
    {
        Some("start")
    } else if exe == "notepad.exe" && matches!(class, "richeditd2dpt" | "richedit50w") {
        Some("editor")
    } else {
        None
    }
}

#[test]
fn field_categories_are_scoped_to_the_app_and_control() {
    assert_eq!(
        field_kind("msedge.exe", "address and search bar", "omniboxviewviews"),
        Some("address")
    );
    assert_eq!(field_kind("chrome.exe", "address and search bar", "input"), None);
    assert_eq!(field_kind("chrome.exe", "search", "input"), Some("search"));
    assert_eq!(field_kind("searchhost.exe", "tìm kiếm", ""), Some("start"));
    assert_eq!(field_kind("notepad.exe", "", "richeditd2dpt"), Some("editor"));
    assert_eq!(field_kind("notepad.exe", "file name", "edit"), None);
    assert_eq!(field_kind("other.exe", "search", "edit"), None);
}

pub fn start(args: &[String]) -> Result<(), String> {
    let [url, provider] = args else {
        return Err("missing voice session parameters".into());
    };
    let fake = matches!(provider.as_str(), "offline-test" | "offline-live");
    let live = matches!(
        provider.as_str(),
        "live-gemini" | "live-openai" | "live-qwen" | "offline-live"
    );
    if !live && !matches!(provider.as_str(), "muse" | "gemini" | "deepseek-flash" | "offline-test") {
        return Err("unknown desktop provider".into());
    }
    let mut cfg = ClientConfig::new(crate::CLIENT_NAME);
    let automatic = !fake
        && url.starts_with("ws://127.0.0.1:")
        && std::env::var("FREEFALL_VOICE_AUTOMATIC").as_ref().ok() == Some(url);
    if !fake {
        let permission = if live {
            format!(
                "Freefall Live • {provider}\n\nCho phép điều khiển chuột và bàn phím trên desktop? Trong cả phiên, kể cả khi bạn im lặng, âm thanh mic và ảnh màn hình chính sẽ được truyền tới nhà cung cấp này. Có thể phát sinh phí. Người khác ở gần mic cũng có thể ra lệnh.\n\nEsc hai lần hoặc Dừng để ngắt phiên."
            )
        } else {
            format!(
                "Cho phép Freefall điều khiển chuột và bàn phím trên toàn desktop trong phiên này?\n\nMic nghe các câu nói xung quanh. Ảnh màn hình chính và lời đã nhận dạng sẽ gửi tới {provider} khi có lệnh. Ứng dụng có thể mở hoặc chuyển cửa sổ và nhập liệu.\n\nEsc hai lần hoặc Dừng để kết thúc và xóa ngữ cảnh phiên."
            )
        };
        if !automatic && !ask(&permission) {
            return Err("Đã hủy quyền phiên.".into());
        }
        cfg.mode = Mode::Drive;
        cfg.drive_consent = true;
    }
    let backend = if fake {
        fakes::backends(None).0
    } else {
        #[cfg(windows)]
        {
            crate::win::init()?;
            crate::win::backends(None, false)?
        }
        #[cfg(not(windows))]
        {
            return Err("Desktop needs Windows".into());
        }
    };
    let timeout = Duration::from_secs(5);
    let mut client = Client::new(cfg, WsTransport::connect(url, timeout)?, backend);
    #[cfg(windows)]
    if !fake {
        let monitor = crate::win::monitor::Monitor::start()?;
        client.set_user_monitor(Box::new(move || monitor.drain()));
    }
    client.start(timeout)?;
    client.voice_session(if automatic { |_| false } else { confirm }, |verb| {
        report("ACTION", verb)
    })?;
    let (tx, rx) = mpsc::sync_channel(1);
    std::thread::spawn(move || {
        for line in io::stdin().lock().lines().map_while(Result::ok) {
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    #[cfg(windows)]
    let (lookup, requests) = mpsc::sync_channel::<String>(1);
    #[cfg(windows)]
    if live && !fake {
        // A slow accessibility provider must not block the Esc monitor or the capture loop.
        std::thread::spawn(move || {
            let Ok(()) = crate::win::init() else { return };
            let Ok(mut ax) = crate::win::ax::WinAx::new(false) else {
                return;
            };
            for request in requests {
                let mut fields = request.splitn(3, ' ');
                let (Some(id), Some(role), Some(label)) = (fields.next(), fields.next(), fields.next()) else {
                    continue;
                };
                if id.len() != 32 || !id.bytes().all(|b| b.is_ascii_hexdigit()) || label.len() > 768 {
                    continue;
                }
                let point = ax.locate(label, role).unwrap_or_else(|| "miss".into());
                report("LOCATED", &format!("{id} {point}"));
            }
        });
    }
    report("READY", if live && !fake { "refresh locate" } else { "refresh" });
    let mut started = None;
    let mut last_capture = Instant::now();

    loop {
        client.poll_user()?;
        if client.stopped() {
            report("STOP", "Esc × 2");
            return Ok(());
        }
        match rx.try_recv() {
            Err(TryRecvError::Disconnected) => return Ok(()),
            Err(TryRecvError::Empty) => (),
            Ok(text) => {
                #[cfg(windows)]
                if live
                    && !fake
                    && started.is_some()
                    && let Some(query) = text.strip_prefix("LOCATE ")
                {
                    let _ = lookup.try_send(query.to_owned());
                    continue;
                }
                if live && started.is_some() && text == "REFRESH" {
                    if client.capture_once()? {
                        last_capture = Instant::now();
                    }
                    continue;
                }
                #[cfg(windows)]
                if !fake
                    && started.is_some()
                    && let Some(id) = text.strip_prefix("FOCUS ")
                    && id.len() == 32
                    && id.bytes().all(|b| b.is_ascii_hexdigit())
                {
                    report("FOCUS", &format!("{id} {}", focused_field().unwrap_or("unknown")));
                    continue;
                }
                if started.is_some() || text.trim().is_empty() {
                    return Err("invalid or overlapping request".into());
                }
                if live && text != "LIVE" {
                    return Err("invalid Live start".into());
                }
                client.voice_active(true);
                if !client.capture_once()? {
                    return Err("Không chụp được màn hình.".into());
                }
                last_capture = Instant::now();
                started = Some(last_capture);

                if live {
                    report("LIVE", "screen");
                } else {
                    client.send_text(&text)?;
                    report("STATUS", "Đã gửi lệnh • Đang phân tích màn hình");
                }
            }
        }
        if let Some(start) = started {
            if !live && start.elapsed() > Duration::from_secs(120) {
                return Err("Hết thời gian xử lý.".into());
            }
            if last_capture.elapsed() >= Duration::from_secs(1) {
                client.capture_once()?;
                last_capture = Instant::now();
            }
        }
        let event = client.pump(Duration::from_millis(60))?;
        if client.stopped() {
            report("STOP", "Esc × 2");
            return Ok(());
        }
        match event {
            Some(BrainEvent::Say(s)) => report("SAY", &s.text),
            Some(BrainEvent::Error(e)) => return Err(format!("Brain: {}", e.code)),
            Some(BrainEvent::TaskUpdated(t))
                if !live
                    && started.is_some()
                    && t.origin.as_deref() == Some("user")
                    && matches!(t.state.as_str(), "done" | "stopped") =>
            {
                started = None;
                let failed = client.results.iter().any(|r| !r.ok);
                client.voice_active(false);
                report("END", if t.state == "done" && !failed { "ok" } else { "stopped" });
            }
            _ => (),
        }
    }
}
