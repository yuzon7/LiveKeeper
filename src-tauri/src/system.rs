//! Windows 系統整合: DPAPI 加密、全螢幕遊戲偵測、限速器、低優先權、防睡眠與開機自啟動。

use base64::{engine::general_purpose::STANDARD as BASE64, Engine as _};
use parking_lot::Mutex;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio_util::sync::CancellationToken;

const DPAPI_PREFIX: &str = "dpapi:";
const RUN_KEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
const RUN_NAME: &str = "LiveKeeper";
const LEGACY_RUN_NAME: &str = "TwitchVodRecorder";
const TASK_NAME: &str = "LiveKeeper";

#[cfg(windows)]
fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

/// 以 Windows DPAPI 加密敏感字串 (與 Python v1.0.3 的 `"dpapi:<base64>"` 格式 100% 相容)。
#[cfg(windows)]
pub fn protect_secret(text: &str) -> Result<String, String> {
    use windows_sys::Win32::Security::Cryptography::{
        CryptProtectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
    };
    use windows_sys::Win32::Foundation::LocalFree;

    if text.is_empty() {
        return Ok(String::new());
    }
    if text.starts_with(DPAPI_PREFIX) {
        return Ok(text.to_string());
    }

    let raw = text.as_bytes();
    let in_blob = CRYPT_INTEGER_BLOB {
        cbData: raw.len() as u32,
        pbData: raw.as_ptr() as *mut u8,
    };
    let mut out_blob = CRYPT_INTEGER_BLOB {
        cbData: 0,
        pbData: std::ptr::null_mut(),
    };
    let desc = to_wide_null("LiveKeeper");
    let ok = unsafe {
        CryptProtectData(
            &in_blob,
            desc.as_ptr(),
            std::ptr::null(),
            std::ptr::null_mut(),
            std::ptr::null(),
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out_blob,
        )
    };
    if ok == 0 {
        return Err("CryptProtectData failed".to_string());
    }
    let cipher = unsafe { std::slice::from_raw_parts(out_blob.pbData, out_blob.cbData as usize) }.to_vec();
    unsafe {
        LocalFree(out_blob.pbData as _);
    }
    Ok(format!("{}{}", DPAPI_PREFIX, BASE64.encode(&cipher)))
}

#[cfg(not(windows))]
pub fn protect_secret(text: &str) -> Result<String, String> {
    Ok(text.to_string())
}

/// 解密 DPAPI 字串；相容舊版明文直接回傳；毀損時回傳空字串。
#[cfg(windows)]
pub fn unprotect_secret(value: &str) -> String {
    use windows_sys::Win32::Security::Cryptography::{
        CryptUnprotectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
    };
    use windows_sys::Win32::Foundation::LocalFree;

    if value.is_empty() {
        return String::new();
    }
    let Some(encoded) = value.strip_prefix(DPAPI_PREFIX) else {
        return value.to_string();
    };
    let Ok(cipher) = BASE64.decode(encoded.trim()) else {
        return String::new();
    };
    if cipher.is_empty() {
        return String::new();
    }

    let in_blob = CRYPT_INTEGER_BLOB {
        cbData: cipher.len() as u32,
        pbData: cipher.as_ptr() as *mut u8,
    };
    let mut out_blob = CRYPT_INTEGER_BLOB {
        cbData: 0,
        pbData: std::ptr::null_mut(),
    };
    let ok = unsafe {
        CryptUnprotectData(
            &in_blob,
            std::ptr::null_mut(),
            std::ptr::null(),
            std::ptr::null_mut(),
            std::ptr::null(),
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out_blob,
        )
    };
    if ok == 0 {
        return String::new();
    }
    let plain = unsafe { std::slice::from_raw_parts(out_blob.pbData, out_blob.cbData as usize) }.to_vec();
    unsafe {
        LocalFree(out_blob.pbData as _);
    }
    String::from_utf8(plain).unwrap_or_default()
}

#[cfg(not(windows))]
pub fn unprotect_secret(value: &str) -> String {
    value.to_string()
}

/// 前景是否為全螢幕程式 (獨占全螢幕或無邊框視窗)。
#[cfg(windows)]
pub fn fullscreen_active() -> bool {
    use windows_sys::Win32::Foundation::RECT;
    use windows_sys::Win32::Graphics::Gdi::{
        GetMonitorInfoW, MonitorFromWindow, MONITORINFO, MONITOR_DEFAULTTONEAREST,
    };
    use windows_sys::Win32::UI::Shell::{SHQueryUserNotificationState, QUNS_RUNNING_D3D_FULL_SCREEN};
    use windows_sys::Win32::UI::WindowsAndMessaging::{GetClassNameW, GetForegroundWindow, GetWindowRect};

    unsafe {
        let mut state = 0i32;
        if SHQueryUserNotificationState(&mut state) == 0 && state == QUNS_RUNNING_D3D_FULL_SCREEN {
            return true;
        }
        let hwnd = GetForegroundWindow();
        if hwnd.is_null() {
            return false;
        }
        let mut buf = [0u16; 64];
        let len = GetClassNameW(hwnd, buf.as_mut_ptr(), buf.len() as i32);
        if len > 0 {
            let class_name = String::from_utf16_lossy(&buf[..len as usize]);
            if matches!(
                class_name.as_str(),
                "Progman" | "WorkerW" | "Shell_TrayWnd" | "XamlExplorerHostIslandWindow"
            ) {
                return false;
            }
        }
        let mut rect = RECT {
            left: 0,
            top: 0,
            right: 0,
            bottom: 0,
        };
        if GetWindowRect(hwnd, &mut rect) == 0 {
            return false;
        }
        let monitor = MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST);
        let mut info = MONITORINFO {
            cbSize: std::mem::size_of::<MONITORINFO>() as u32,
            rcMonitor: RECT {
                left: 0,
                top: 0,
                right: 0,
                bottom: 0,
            },
            rcWork: RECT {
                left: 0,
                top: 0,
                right: 0,
                bottom: 0,
            },
            dwFlags: 0,
        };
        if GetMonitorInfoW(monitor, &mut info) == 0 {
            return false;
        }
        let s = info.rcMonitor;
        rect.left <= s.left && rect.top <= s.top && rect.right >= s.right && rect.bottom >= s.bottom
    }
}

#[cfg(not(windows))]
pub fn fullscreen_active() -> bool {
    false
}

/// 離開全螢幕後保留 30 秒冷卻，避免 Alt+Tab 或讀取畫面誤判。
pub struct GameMonitor {
    detect: Arc<dyn Fn() -> bool + Send + Sync>,
    cooldown: Duration,
    state: Mutex<(Option<Instant>, Option<Instant>)>, // (last_checked, last_active)
}

impl GameMonitor {
    pub fn new() -> Self {
        Self::with_detector(Arc::new(fullscreen_active), Duration::from_secs(30))
    }

    pub fn with_detector(detect: Arc<dyn Fn() -> bool + Send + Sync>, cooldown: Duration) -> Self {
        Self {
            detect,
            cooldown,
            state: Mutex::new((None, None)),
        }
    }

    pub fn playing(&self) -> bool {
        let mut guard = self.state.lock();
        let now = Instant::now();
        let should_check = guard
            .0
            .map(|c| now.duration_since(c) >= Duration::from_secs(2))
            .unwrap_or(true);
        if should_check {
            guard.0 = Some(now);
            if (self.detect)() {
                guard.1 = Some(now);
            }
        }
        guard
            .1
            .map(|last| now.duration_since(last) <= self.cooldown)
            .unwrap_or(false)
    }
}

/// 所有下載共用的非同步限速器。`rate()` 回傳每秒位元組上限，0 表示不限速。
pub struct RateLimiter {
    rate_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
    state: Mutex<(Instant, f64)>, // (next_slot, last_rate)
}

impl RateLimiter {
    pub fn new(rate_fn: Arc<dyn Fn() -> f64 + Send + Sync>) -> Self {
        Self {
            rate_fn,
            state: Mutex::new((Instant::now(), 0.0)),
        }
    }

    pub async fn wait_async(&self, size: u64, cancel: &CancellationToken) {
        let rate = (self.rate_fn)();
        if rate <= 0.0 {
            return;
        }
        let turn = {
            let mut guard = self.state.lock();
            let now = Instant::now();
            if (guard.1 - rate).abs() > 1.0 {
                guard.1 = rate;
                guard.0 = now;
            }
            let base = if guard.0 > now { guard.0 } else { now };
            let next = base + Duration::from_secs_f64(size as f64 / rate);
            guard.0 = next;
            next
        };

        loop {
            let now = Instant::now();
            if now >= turn || ((self.rate_fn)() - rate).abs() > 1.0 {
                return;
            }
            let rem = turn.duration_since(now).min(Duration::from_millis(500));
            tokio::select! {
                _ = cancel.cancelled() => return,
                _ = tokio::time::sleep(rem) => {}
            }
        }
    }
}

#[cfg(windows)]
pub fn lower_own_priority() {
    use windows_sys::Win32::System::Threading::{
        GetCurrentProcess, SetPriorityClass, BELOW_NORMAL_PRIORITY_CLASS,
    };
    unsafe {
        SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS);
    }
}

#[cfg(not(windows))]
pub fn lower_own_priority() {}

/// 讓 ffmpeg 只用閒置 CPU，並把磁碟存取降為低優先 (IoPriorityLow)。
#[cfg(windows)]
pub fn lower_process_priority(raw_handle: std::os::windows::io::RawHandle) {
    use windows_sys::Win32::System::Threading::{SetPriorityClass, IDLE_PRIORITY_CLASS};

    #[link(name = "ntdll")]
    extern "system" {
        fn NtSetInformationProcess(
            process_handle: *mut std::ffi::c_void,
            process_information_class: u32,
            process_information: *const std::ffi::c_void,
            process_information_length: u32,
        ) -> i32;
    }

    unsafe {
        SetPriorityClass(raw_handle as _, IDLE_PRIORITY_CLASS);
        let level: u32 = 1; // IoPriorityLow
        NtSetInformationProcess(raw_handle as _, 33, &level as *const u32 as _, 4);
    }
}

/// 阻止系統睡眠 (螢幕仍可正常關閉)。
#[cfg(windows)]
pub fn keep_awake(enabled: bool) {
    use windows_sys::Win32::System::Power::{
        SetThreadExecutionState, ES_CONTINUOUS, ES_SYSTEM_REQUIRED,
    };
    unsafe {
        let flags = if enabled {
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        } else {
            ES_CONTINUOUS
        };
        SetThreadExecutionState(flags);
    }
}

#[cfg(not(windows))]
pub fn keep_awake(_enabled: bool) {}

/// 由固定的執行緒控制防睡眠。`SetThreadExecutionState` 以執行緒為單位，
/// 若在 tokio 工作執行緒間切換呼叫，設定後會無法解除。
pub struct AwakeKeeper {
    sender: std::sync::mpsc::Sender<bool>,
    current: bool,
}

impl AwakeKeeper {
    pub fn new() -> Self {
        let (sender, receiver) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for enabled in receiver {
                keep_awake(enabled);
            }
        });
        Self { sender, current: false }
    }

    pub fn set(&mut self, enabled: bool) {
        if enabled != self.current {
            self.current = enabled;
            let _ = self.sender.send(enabled);
        }
    }
}

/// 啟動階段 (視窗尚未建立) 的錯誤訊息。
#[cfg(windows)]
pub fn alert(text: &str) {
    use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR};
    let body = to_wide_null(text);
    let title = to_wide_null("LiveKeeper");
    unsafe {
        MessageBoxW(std::ptr::null_mut(), body.as_ptr(), title.as_ptr(), MB_ICONERROR);
    }
}

#[cfg(not(windows))]
pub fn alert(text: &str) {
    eprintln!("{text}");
}

/// 登記通知來源名稱。免安裝版沒有開始功能表捷徑，未登記時 Windows 不會顯示通知。
#[cfg(windows)]
pub fn register_notification_source(app_id: &str) {
    use windows_sys::Win32::System::Registry::{RegSetKeyValueW, HKEY_CURRENT_USER, REG_SZ};
    let subkey = to_wide_null(&format!(r"Software\Classes\AppUserModelId\{app_id}"));
    let name = to_wide_null("DisplayName");
    let value = to_wide_null("LiveKeeper");
    unsafe {
        RegSetKeyValueW(
            HKEY_CURRENT_USER,
            subkey.as_ptr(),
            name.as_ptr(),
            REG_SZ,
            value.as_ptr() as _,
            (value.len() * 2) as u32,
        );
    }
}

#[cfg(not(windows))]
pub fn register_notification_source(_app_id: &str) {}

/// 查詢 Windows 是否偏好深色模式。
#[cfg(windows)]
pub fn system_prefers_dark() -> bool {
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegOpenKeyExW, RegQueryValueExW, HKEY_CURRENT_USER, KEY_READ, REG_DWORD,
    };

    let subkey = to_wide_null(r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize");
    let val_name = to_wide_null("AppsUseLightTheme");
    unsafe {
        let mut hkey = std::ptr::null_mut();
        if RegOpenKeyExW(HKEY_CURRENT_USER, subkey.as_ptr(), 0, KEY_READ, &mut hkey) != 0 {
            return false;
        }
        let mut data: u32 = 1;
        let mut data_size: u32 = 4;
        let mut reg_type: u32 = REG_DWORD;
        let status = RegQueryValueExW(
            hkey,
            val_name.as_ptr(),
            std::ptr::null_mut(),
            &mut reg_type,
            &mut data as *mut u32 as *mut u8,
            &mut data_size,
        );
        RegCloseKey(hkey);
        status == 0 && data == 0
    }
}

#[cfg(not(windows))]
pub fn system_prefers_dark() -> bool {
    false
}

fn start_command() -> String {
    let exe = std::env::current_exe()
        .ok()
        .and_then(|p| p.canonicalize().ok().or(Some(p)))
        .map(|p| {
            let s = p.to_string_lossy().to_string();
            s.strip_prefix(r"\\?\").unwrap_or(&s).to_string()
        })
        .unwrap_or_default();
    format!("\"{}\" --tray", exe)
}

#[cfg(windows)]
fn legacy_scheduled_task_exists() -> bool {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    std::process::Command::new("schtasks")
        .args(["/Query", "/TN", TASK_NAME])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

#[cfg(windows)]
fn clear_legacy_scheduled_task(allow_elevate: bool) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    if !legacy_scheduled_task_exists() {
        return;
    }
    let deleted = std::process::Command::new("schtasks")
        .args(["/Delete", "/TN", TASK_NAME, "/F"])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false);
    if !deleted && allow_elevate {
        use windows_sys::Win32::UI::Shell::ShellExecuteW;
        let verb = to_wide_null("runas");
        let file = to_wide_null("schtasks.exe");
        let params = to_wide_null(&format!("/Delete /TN \"{}\" /F", TASK_NAME));
        unsafe {
            ShellExecuteW(
                std::ptr::null_mut(),
                verb.as_ptr(),
                file.as_ptr(),
                params.as_ptr(),
                std::ptr::null(),
                0,
            );
        }
    }
}

#[cfg(windows)]
pub fn autostart_enabled() -> bool {
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegOpenKeyExW, RegQueryValueExW, HKEY_CURRENT_USER, KEY_READ,
    };

    let subkey = to_wide_null(RUN_KEY);
    let val_name = to_wide_null(RUN_NAME);
    unsafe {
        let mut hkey = std::ptr::null_mut();
        if RegOpenKeyExW(HKEY_CURRENT_USER, subkey.as_ptr(), 0, KEY_READ, &mut hkey) != 0 {
            return false;
        }
        let mut size: u32 = 0;
        let status = RegQueryValueExW(
            hkey,
            val_name.as_ptr(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            &mut size,
        );
        if status != 0 || size == 0 {
            RegCloseKey(hkey);
            return false;
        }
        let mut buf = vec![0u16; (size as usize + 1) / 2];
        let status = RegQueryValueExW(
            hkey,
            val_name.as_ptr(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            buf.as_mut_ptr() as *mut u8,
            &mut size,
        );
        RegCloseKey(hkey);
        if status != 0 {
            return false;
        }
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        let actual = String::from_utf16_lossy(&buf[..end]).trim().to_lowercase();
        let expected = start_command().trim().to_lowercase();
        actual == expected
    }
}

#[cfg(not(windows))]
pub fn autostart_enabled() -> bool {
    false
}

#[cfg(windows)]
pub fn set_autostart(enabled: bool) -> Result<(), String> {
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegDeleteValueW, RegOpenKeyExW, RegSetValueExW, HKEY_CURRENT_USER,
        KEY_SET_VALUE, REG_SZ,
    };

    let subkey = to_wide_null(RUN_KEY);
    let legacy_name = to_wide_null(LEGACY_RUN_NAME);
    let run_name = to_wide_null(RUN_NAME);

    unsafe {
        let mut hkey = std::ptr::null_mut();
        if RegOpenKeyExW(HKEY_CURRENT_USER, subkey.as_ptr(), 0, KEY_SET_VALUE, &mut hkey) != 0 {
            return Err("無法開啟 Windows 開機啟動機碼".to_string());
        }
        RegDeleteValueW(hkey, legacy_name.as_ptr());
        let res = if enabled {
            let cmd = to_wide_null(&start_command());
            RegSetValueExW(
                hkey,
                run_name.as_ptr(),
                0,
                REG_SZ,
                cmd.as_ptr() as *const u8,
                (cmd.len() * 2) as u32,
            )
        } else {
            RegDeleteValueW(hkey, run_name.as_ptr());
            0
        };
        RegCloseKey(hkey);
        if res != 0 {
            return Err(format!("設定開機啟動失敗 (代碼 {})", res));
        }
    }
    clear_legacy_scheduled_task(true);
    Ok(())
}

#[cfg(not(windows))]
pub fn set_autostart(_enabled: bool) -> Result<(), String> {
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dpapi_roundtrip_and_plaintext_compat() {
        let secret = "super_secret_twitch_token_12345";
        let encrypted = protect_secret(secret).unwrap();
        assert!(encrypted.starts_with("dpapi:"));
        assert_eq!(unprotect_secret(&encrypted), secret);
        assert_eq!(unprotect_secret("legacy_plain_token"), "legacy_plain_token");
        assert_eq!(unprotect_secret("dpapi:!!!invalid_base64!!!"), "");
    }
}
