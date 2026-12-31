//! LiveKeeper Tauri v2 應用程式進入點、系統匣整合與前端 RPC 命令。

pub mod engine;
pub mod files;
pub mod jobs;
pub mod logs;
pub mod net;
pub mod package;
pub mod playlist;
pub mod system;
pub mod twitch;
pub mod update;

use chrono::Utc;
use jobs::{AppStateSnapshot, JobDetails, Manager, SettingsStore, Streamer};
use parking_lot::Mutex;
use std::collections::HashMap;
use std::fs::File;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager as TauriManager, State, WindowEvent};
use tauri_plugin_notification::NotificationExt;
use twitch::SearchChannelResult;
use update::UpdateInfo;

const APP_ID: &str = "com.yuzon7.livekeeper";
const NOTIFY_COOLDOWN: Duration = Duration::from_secs(60);
pub const APP_VERSION: &str = env!("CARGO_PKG_VERSION");

struct AppRuntime {
    manager: Arc<Manager>,
    update_info: Mutex<Option<UpdateInfo>>,
    _instance_lock: File,
}

#[tauri::command]
fn get_state(state: State<'_, AppRuntime>) -> AppStateSnapshot {
    state.manager.snapshot()
}

#[tauri::command]
fn get_version() -> String {
    APP_VERSION.to_string()
}

#[tauri::command]
fn get_update_info(state: State<'_, AppRuntime>) -> Option<UpdateInfo> {
    state.update_info.lock().clone()
}

/// 建立下載任務，回傳無法辨識的內容讓使用者修正。
#[tauri::command]
fn add_urls(state: State<'_, AppRuntime>, urls: Vec<String>) -> Vec<String> {
    let mut rejected = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for raw in urls {
        let text = raw.trim();
        if text.is_empty() || !seen.insert(text.to_string()) {
            continue;
        }
        if twitch::identify(text).is_some() {
            state
                .manager
                .add(text.to_string(), false, String::new(), String::new(), false);
        } else {
            rejected.push(text.to_string());
        }
    }
    rejected
}

#[tauri::command]
fn confirm_job(state: State<'_, AppRuntime>, job_id: u64, name: String) -> Result<(), String> {
    state.manager.confirm(job_id, name)
}

#[tauri::command]
fn stop_job(state: State<'_, AppRuntime>, job_id: u64) {
    state.manager.request_stop(job_id);
}

#[tauri::command]
fn resume_job(state: State<'_, AppRuntime>, job_id: u64, keep_only: bool) -> Result<(), String> {
    state.manager.resume(job_id, keep_only)
}

/// 刪除大量分片可能要幾秒，不能占用介面執行緒。
#[tauri::command(async)]
fn discard_job(state: State<'_, AppRuntime>, job_id: u64) -> Result<bool, String> {
    state.manager.discard(job_id)
}

#[tauri::command]
fn clear_done(state: State<'_, AppRuntime>) {
    state.manager.clear_done();
}

#[tauri::command]
fn job_details(state: State<'_, AppRuntime>, job_id: u64) -> Option<JobDetails> {
    state.manager.job_details(job_id)
}

#[tauri::command]
fn move_jobs(state: State<'_, AppRuntime>, job_ids: Vec<u64>, delta: i32) -> bool {
    state.manager.move_jobs(&job_ids, delta)
}

#[tauri::command]
async fn search_channels(
    state: State<'_, AppRuntime>,
    query: String,
) -> Result<Vec<SearchChannelResult>, String> {
    state
        .manager
        .twitch
        .search_channels(&query, 6)
        .await
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn add_streamer(state: State<'_, AppRuntime>, login: String, name: String) -> Result<(), String> {
    let Some(login) = twitch::parse_login(&login) else {
        return Err("請輸入頻道帳號（英文、數字、底線）或 twitch.tv/頻道 網址。".to_string());
    };
    if state.manager.settings.snapshot().streamers.iter().any(|s| s.login == login) {
        return Ok(()); // 已在清單中，保留原本的勾選
    }
    state.manager.settings.update(|s| {
        s.streamers.push(Streamer {
            name,
            login: login.clone(),
            record: true,
            vod: false,
            since: String::new(),
        });
    })?;
    state.manager.forget_live(&login);
    state.manager.poll_soon();
    Ok(())
}

#[tauri::command]
fn update_streamer(
    state: State<'_, AppRuntime>,
    login: String,
    record: bool,
    vod: bool,
) -> Result<(), String> {
    let mut turned_record_on = false;
    state.manager.settings.update(|s| {
        if let Some(st) = s.streamers.iter_mut().find(|x| x.login == login) {
            turned_record_on = record && !st.record;
            // 只抓「這次勾選之後」結束的 VOD，重新勾選要重新起算
            if vod != st.vod {
                st.since = if vod { Utc::now().to_rfc3339() } else { String::new() };
            }
            st.record = record;
            st.vod = vod;
        }
    })?;
    if turned_record_on {
        state.manager.forget_live(&login);
    }
    state.manager.poll_soon();
    Ok(())
}

#[tauri::command]
fn remove_streamer(state: State<'_, AppRuntime>, login: String) -> Result<(), String> {
    state.manager.settings.update(|s| s.streamers.retain(|x| x.login != login))?;
    state.manager.forget_streamer(&login);
    Ok(())
}

#[tauri::command]
fn reorder_streamers(state: State<'_, AppRuntime>, logins: Vec<String>) -> Result<(), String> {
    state.manager.settings.update(|s| {
        // 穩定排序：未列出的實況主維持原本順序排在最後
        s.streamers
            .sort_by_key(|st| logins.iter().position(|l| *l == st.login).unwrap_or(usize::MAX));
    })
}

#[tauri::command]
fn toggle_watching(state: State<'_, AppRuntime>, watching: bool) -> Result<(), String> {
    state.manager.set_watching(watching)
}

#[derive(serde::Deserialize)]
struct SettingsPatch {
    save_dir: Option<String>,
    temp_dir: Option<String>,
    workers: Option<usize>,
    limit_mode: Option<String>,
    limit_mb: Option<f64>,
    by_channel: Option<bool>,
    theme: Option<String>,
    notify_mode: Option<String>,
    autostart: Option<bool>,
}

#[tauri::command]
fn update_settings(state: State<'_, AppRuntime>, patch: SettingsPatch) -> Result<(), String> {
    // 設定視窗每次都送出全部欄位；沒有改這一項時不可動登錄檔，否則會刪掉別的資料夾那一份的開機啟動
    if let Some(enable_auto) = patch.autostart.filter(|&v| v != system::autostart_enabled()) {
        system::set_autostart(enable_auto)?;
    }
    state.manager.settings.update(|s| {
        if let Some(v) = patch.save_dir {
            s.save_dir = v;
        }
        if let Some(v) = patch.temp_dir {
            s.temp_dir = v;
        }
        if let Some(v) = patch.workers {
            s.workers = v.clamp(1, 64);
        }
        if let Some(v) = patch.limit_mode {
            s.limit_mode = v;
        }
        if let Some(v) = patch.limit_mb {
            s.limit_mb = v.clamp(0.1, 500.0);
        }
        if let Some(v) = patch.by_channel {
            s.by_channel = v;
        }
        if let Some(v) = patch.theme {
            s.theme = v;
        }
        if let Some(v) = patch.notify_mode {
            if matches!(v.as_str(), "errors" | "all" | "off") {
                s.notify_mode = v;
            }
        }
    })
}

#[tauri::command]
async fn verify_auth_token(
    state: State<'_, AppRuntime>,
    token: String,
) -> Result<Option<(String, String)>, String> {
    let trimmed = token.trim();
    if trimmed.is_empty() {
        return Ok(None);
    }
    state.manager.twitch.whoami(Some(trimmed)).await.map_err(|e| e.to_string())
}

#[tauri::command]
async fn check_current_auth(state: State<'_, AppRuntime>) -> Result<Option<(String, String)>, String> {
    state.manager.twitch.whoami(None).await.map_err(|e| e.to_string())
}

#[tauri::command]
fn save_auth_token(state: State<'_, AppRuntime>, token: String) -> Result<(), String> {
    let cleaned = token.trim().to_string();
    state.manager.settings.update(|s| {
        s.auth_token = cleaned;
    })?;
    state.manager.on_auth_changed();
    Ok(())
}

#[tauri::command]
fn open_in_explorer(path: String) -> Result<(), String> {
    let p = PathBuf::from(&path);
    #[cfg(windows)]
    {
        if p.is_file() {
            use std::os::windows::process::CommandExt;
            // explorer 以逗號分隔參數，路徑必須自行加引號
            std::process::Command::new("explorer.exe")
                .raw_arg(format!("/select,\"{path}\""))
                .spawn()
                .map_err(|e| e.to_string())?;
        } else {
            let dir = if p.is_dir() {
                path
            } else {
                p.parent()
                    .map(|x| x.to_string_lossy().to_string())
                    .unwrap_or(path)
            };
            std::process::Command::new("explorer.exe")
                .arg(&dir)
                .spawn()
                .map_err(|e| e.to_string())?;
        }
    }
    Ok(())
}

#[tauri::command]
fn quit_app(app: AppHandle) {
    shut_down_and_exit(&app);
}

/// 先隱藏視窗，在背景讓任務收尾後結束。
fn shut_down_and_exit(app: &AppHandle) {
    let manager = app.state::<AppRuntime>().manager.clone();
    if manager.is_closing() {
        return;
    }
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.hide();
    }
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        manager.shutdown().await;
        app.exit(0);
    });
}

fn main_window_visible(app: &AppHandle) -> bool {
    app.get_webview_window("main")
        .map(|w| w.is_visible().unwrap_or(false) && !w.is_minimized().unwrap_or(false))
        .unwrap_or(false)
}

/// 視窗開著時顯示在視窗內；縮到系統匣時改用 Windows 通知 (不出聲)。
fn deliver_notification(app: &AppHandle, event: &jobs::AppEvent) {
    if main_window_visible(app) {
        let _ = app.emit("app-notification", event);
        return;
    }
    if let Err(e) = app.notification().builder().title(&event.title).body(&event.body).show() {
        logs::warn("livekeeper", &format!("Failed to show notification: {e}"));
    }
}

fn tray_tooltip(snap: &AppStateSnapshot) -> String {
    let active = snap.jobs.iter().filter(|j| j.state.is_active()).count();
    let recording = snap
        .jobs
        .iter()
        .filter(|j| j.live && j.state == jobs::JobState::Running)
        .count();
    let errors = snap.jobs.iter().filter(|j| j.state == jobs::JobState::Error).count();
    let mut status = if active > 0 {
        format!("錄製中 {}，其他任務 {}", recording, active - recording)
    } else if snap.settings.watching {
        "監看中".to_string()
    } else {
        "已暫停監看".to_string()
    };
    if errors > 0 {
        status.push_str(&format!("，失敗 {errors}"));
    }
    format!("LiveKeeper v{APP_VERSION}\n{status}")
}

/// 未攔截的程式錯誤寫入日誌與 error.log，方便使用者回報。
fn install_panic_log(data_dir: PathBuf) {
    let default_hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        let text = logs::redact_secrets(&format!(
            "LiveKeeper v{APP_VERSION}\n{info}\n{}",
            std::backtrace::Backtrace::force_capture()
        ));
        let _ = std::fs::write(data_dir.join("error.log"), &text);
        logs::error("livekeeper", &text);
        default_hook(info);
    }));
}

fn show_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

pub fn run() {
    let start_in_tray = std::env::args().any(|a| a == "--tray");
    let data_dir = files::app_data_dir("LiveKeeper");
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| PathBuf::from("."));

    files::migrate_legacy_settings(&exe_dir, &data_dir);
    logs::setup_logging(&data_dir);
    install_panic_log(data_dir.clone());
    system::lower_own_priority();

    // 單一實例鎖定 (.running.lock)
    let lock_path = data_dir.join(".running.lock");
    let instance_lock = match files::lock_file_exclusive(&lock_path) {
        Ok(file) => file,
        Err(_) => {
            logs::info("livekeeper", "Another instance is already running; exiting.");
            if !start_in_tray {
                system::alert("程式已經在執行，請點系統匣 (右下角) 的圖示開啟視窗。");
            }
            return;
        }
    };

    let settings = Arc::new(SettingsStore::load(data_dir.join("settings.json")));
    let ffmpeg = package::find_ffmpeg(&[exe_dir.clone(), data_dir.clone()]);
    if ffmpeg.is_none() {
        logs::warn("livekeeper", "ffmpeg.exe not found in exe directory or PATH.");
    }
    let ffmpeg_missing = ffmpeg.is_none();
    let manager = Manager::new(settings.clone(), ffmpeg);
    if ffmpeg_missing {
        manager.notify(
            "找不到 ffmpeg.exe",
            "影片將無法封裝成 MP4。請把 ffmpeg.exe 放到程式資料夾後重新啟動。",
            None,
            "error",
        );
    }
    system::register_notification_source(APP_ID);

    let runtime = AppRuntime {
        manager: manager.clone(),
        update_info: Mutex::new(None),
        _instance_lock: instance_lock,
    };

    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_notification::init())
        .manage(runtime)
        .setup(move |app| {
            // 系統匣圖示與右鍵選單
            let open_item = MenuItem::with_id(app, "open", "開啟 LiveKeeper", true, None::<&str>)?;
            let toggle_item = MenuItem::with_id(app, "toggle_watch", "切換監看開關", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", "結束程式", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&open_item, &toggle_item, &quit_item])?;

            let mut tray_builder = TrayIconBuilder::with_id("main")
                .menu(&menu)
                .tooltip("LiveKeeper")
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open" => show_main_window(app),
                    "toggle_watch" => {
                        let st = app.state::<AppRuntime>();
                        let cur = st.manager.settings.snapshot().watching;
                        let _ = st.manager.set_watching(!cur);
                    }
                    "quit" => {
                        // 有任務進行中時先回到視窗確認
                        if app.state::<AppRuntime>().manager.has_active_jobs() {
                            show_main_window(app);
                            let _ = app.emit("confirm-quit", ());
                        } else {
                            shut_down_and_exit(app);
                        }
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show_main_window(tray.app_handle());
                    }
                });

            if let Some(icon) = app.default_window_icon() {
                tray_builder = tray_builder.icon(icon.clone());
            }
            let _tray = tray_builder.build(app)?;

            if !start_in_tray {
                show_main_window(app.handle());
            }

            // 啟動背景服務：載入上次殘留、監看直播主、版本檢查、定期推送狀態給前端
            let app_handle = app.handle().clone();
            let mgr = manager.clone();
            tauri::async_runtime::spawn(async move {
                mgr.load_leftovers(true);
                mgr.start_watching();

                let mgr_for_auth = mgr.clone();
                tokio::spawn(async move { mgr_for_auth.check_saved_auth().await });

                // 檢查新版 (非阻塞)
                let handle_for_upd = app_handle.clone();
                tokio::spawn(async move {
                    if let Some(info) = update::check_latest_version(APP_VERSION, "yuzon7/LiveKeeper").await {
                        let st = handle_for_upd.state::<AppRuntime>();
                        *st.update_info.lock() = Some(info.clone());
                        let _ = handle_for_upd.emit("update-available", info);
                    }
                });

                // 狀態推送、防睡眠、系統匣提示與通知。縮到系統匣時放慢並停止推送畫面
                let mut awake = system::AwakeKeeper::new();
                let mut last_tooltip = String::new();
                let mut last_notify: HashMap<String, Instant> = HashMap::new();
                while !mgr.is_closing() {
                    awake.set(mgr.has_active_jobs());

                    let snap = mgr.snapshot();
                    let visible = main_window_visible(&app_handle);
                    if visible {
                        let _ = app_handle.emit("state-update", &snap);
                    }
                    let tooltip = tray_tooltip(&snap);
                    if tooltip != last_tooltip {
                        if let Some(tray) = app_handle.tray_by_id("main") {
                            let _ = tray.set_tooltip(Some(&tooltip));
                        }
                        last_tooltip = tooltip;
                    }

                    let notify_mode = snap.settings.notify_mode.as_str();
                    last_notify.retain(|_, at| at.elapsed() < NOTIFY_COOLDOWN);
                    for ev in mgr.drain_events() {
                        let allow = match notify_mode {
                            "off" => false,
                            "errors" => ev.level == "error",
                            _ => true,
                        };
                        let key = format!("{}|{}", ev.title, ev.body);
                        if allow && !last_notify.contains_key(&key) {
                            last_notify.insert(key, Instant::now());
                            deliver_notification(&app_handle, &ev);
                        }
                    }

                    tokio::time::sleep(Duration::from_millis(if visible { 350 } else { 1000 })).await;
                }
                awake.set(false);
            });

            Ok(())
        })
        .on_window_event(|window, event| {
            // 關閉視窗時縮小到系統匣而非直接結束（由系統匣「結束程式」或 Ctrl+Q 離開）
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .invoke_handler(tauri::generate_handler![
            get_state,
            get_version,
            get_update_info,
            add_urls,
            confirm_job,
            stop_job,
            resume_job,
            discard_job,
            clear_done,
            job_details,
            move_jobs,
            search_channels,
            add_streamer,
            update_streamer,
            remove_streamer,
            reorder_streamers,
            toggle_watching,
            update_settings,
            verify_auth_token,
            check_current_auth,
            save_auth_token,
            open_in_explorer,
            quit_app,
        ])
        .run(tauri::generate_context!())
        .expect("error while running LiveKeeper");
}
