//! 任務管理: 設定持久化 (100% 相容 v1.0.3 settings.json)、手動下載、自動錄製、自動抓 VOD 與重開機續傳。

use crate::engine::{Downloader, LiveFeed, RefreshOutcome, Stats, StopReason};
use crate::files::{self, WorkFolder};
use crate::logs;
use crate::net::{HttpClient, NetError};
use crate::package;
use crate::playlist::{self as pl, CandidateKind, Playlist, ReportSummary, Segment, SegmentState};
use crate::system::{self, GameMonitor, RateLimiter};
use crate::twitch::{identify, SourceKind, TokenProvider, TwitchClient, TwitchError, VideoInfo};
use chrono::{DateTime, Utc};
use parking_lot::{Mutex, RwLock};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::{Notify, Semaphore};
use tokio_util::sync::CancellationToken;

const UNSORTED: &str = "未分類";
const LOW_DISK_BYTES: u64 = 10 * 1024 * 1024 * 1024;
const DISK_CHECK_INTERVAL: Duration = Duration::from_secs(60);
const MAX_DONE_AUTO_JOBS: usize = 50;
const RESUME_RETRY_DELAYS: &[u64] = &[15, 30, 60, 60, 120, 120, 180, 300];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum JobState {
    Waiting,
    Analyzing,
    Confirm,
    Running,
    Packaging,
    Paused,
    Done,
    Error,
}

impl JobState {
    pub fn is_active(self) -> bool {
        matches!(
            self,
            JobState::Waiting | JobState::Analyzing | JobState::Running | JobState::Packaging
        )
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Streamer {
    pub login: String,
    #[serde(default)]
    pub name: String,
    #[serde(default = "default_true")]
    pub record: bool,
    #[serde(default)]
    pub vod: bool,
    #[serde(default)]
    pub since: String,
}

fn default_true() -> bool {
    true
}

pub fn default_save_dir() -> String {
    std::env::var_os("USERPROFILE")
        .map(|p| PathBuf::from(p).join("Videos").join("TwitchVOD"))
        .unwrap_or_else(|| PathBuf::from("TwitchVOD"))
        .to_string_lossy()
        .to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SettingsData {
    #[serde(default = "default_save_dir")]
    pub save_dir: String,
    #[serde(default)]
    pub temp_dir: String,
    #[serde(default = "default_workers")]
    pub workers: usize,
    #[serde(default = "default_limit_mode")]
    pub limit_mode: String,
    #[serde(default = "default_limit_mb")]
    pub limit_mb: f64,
    #[serde(default = "default_true")]
    pub watching: bool,
    #[serde(default = "default_true")]
    pub by_channel: bool,
    #[serde(default)]
    pub theme: String,
    #[serde(default = "default_notify_mode")]
    pub notify_mode: String,
    #[serde(default)]
    pub auth_token: String,
    #[serde(default)]
    pub folders: HashMap<String, String>,
    #[serde(default)]
    pub streamers: Vec<Streamer>,
    #[serde(default)]
    pub handled: Vec<String>,
}

fn default_workers() -> usize {
    16
}
fn default_limit_mode() -> String {
    "game".to_string()
}
fn default_limit_mb() -> f64 {
    3.0
}
fn default_notify_mode() -> String {
    "errors".to_string()
}

impl Default for SettingsData {
    fn default() -> Self {
        Self {
            save_dir: default_save_dir(),
            temp_dir: String::new(),
            workers: 16,
            limit_mode: "game".to_string(),
            limit_mb: 3.0,
            watching: true,
            by_channel: true,
            theme: String::new(),
            notify_mode: "errors".to_string(),
            auth_token: String::new(),
            folders: HashMap::new(),
            streamers: Vec::new(),
            handled: Vec::new(),
        }
    }
}

/// 傳給前端的設定快照（不回傳 auth_token 明文，僅回傳 `has_auth_token`）。
#[derive(Debug, Clone, Serialize)]
pub struct PublicSettings {
    pub save_dir: String,
    pub temp_dir: String,
    pub workers: usize,
    pub limit_mode: String,
    pub limit_mb: f64,
    pub watching: bool,
    pub by_channel: bool,
    pub theme: String,
    pub notify_mode: String,
    pub has_auth_token: bool,
    pub autostart: bool,
    pub system_dark: bool,
    pub streamers: Vec<Streamer>,
}

pub struct SettingsStore {
    path: PathBuf,
    data: RwLock<SettingsData>,
    /// 寫檔共用同一個 .tmp，同時儲存會互相覆蓋。
    save_lock: Mutex<()>,
}

/// 逐欄讀取設定。單一欄位型別不符時只還原該欄的預設值，不能讓整份設定被清空。
fn parse_settings(map: &Map<String, Value>) -> SettingsData {
    if let Ok(parsed) = serde_json::from_value(Value::Object(map.clone())) {
        return parsed;
    }
    let Ok(Value::Object(mut accepted)) = serde_json::to_value(SettingsData::default()) else {
        return SettingsData::default();
    };
    for (key, value) in map {
        let mut value = value.clone();
        if let (true, Value::Array(items)) = (key == "streamers", &mut value) {
            items.retain(|item| serde_json::from_value::<Streamer>(item.clone()).is_ok());
        }
        let Some(previous) = accepted.insert(key.clone(), value) else {
            accepted.remove(key);
            continue;
        };
        if serde_json::from_value::<SettingsData>(Value::Object(accepted.clone())).is_err() {
            logs::warn("livekeeper.jobs", &format!("Ignoring invalid setting: {key}"));
            accepted.insert(key.clone(), previous);
        }
    }
    serde_json::from_value(Value::Object(accepted)).unwrap_or_default()
}

/// 把 .bak 中殘留的明文 auth-token 換成 DPAPI 加密。
fn encrypt_backup_token(settings_path: &Path) {
    let path = PathBuf::from(format!("{}.bak", settings_path.display()));
    let Some(mut map) = files::read_json_object(&path) else {
        return;
    };
    let token = map.get("auth_token").and_then(|v| v.as_str()).unwrap_or("").to_string();
    if token.is_empty() || token.starts_with("dpapi:") {
        return;
    }
    if let Ok(protected) = system::protect_secret(&token) {
        map.insert("auth_token".into(), Value::String(protected));
        let _ = files::write_json_atomic(&path, &Value::Object(map), true, false);
    }
}

impl SettingsStore {
    pub fn load(path: PathBuf) -> Self {
        let mut raw = files::read_json_object(&path);
        if raw.is_none() {
            if path.exists() {
                let bad = PathBuf::from(format!("{}.bad", path.display()));
                let _ = fs::rename(&path, &bad);
            }
            for suffix in [".bak", ".tmp"] {
                let fb = PathBuf::from(format!("{}{}", path.display(), suffix));
                if let Some(map) = files::read_json_object(&fb) {
                    let _ = files::write_json_atomic(&path, &Value::Object(map.clone()), true, false);
                    raw = Some(map);
                    break;
                }
            }
        }

        let mut data = SettingsData::default();
        let mut needs_dpapi_upgrade = false;

        if let Some(map) = raw {
            data = parse_settings(&map);
            if !matches!(data.notify_mode.as_str(), "errors" | "all" | "off") {
                data.notify_mode = "errors".to_string();
            }
            if data.workers < 1 || data.workers > 64 {
                data.workers = 16;
            }
            // 相容舊版 game_limit_mb
            if !map.contains_key("limit_mb") {
                if let Some(old) = map.get("game_limit_mb").and_then(|v| v.as_f64()) {
                    if old > 0.0 {
                        data.limit_mode = "game".to_string();
                        data.limit_mb = old;
                    } else {
                        data.limit_mode = "off".to_string();
                    }
                }
            }
            let raw_token = map
                .get("auth_token")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            data.auth_token = system::unprotect_secret(&raw_token);
            if !raw_token.is_empty() && !raw_token.starts_with("dpapi:") && !data.auth_token.is_empty() {
                needs_dpapi_upgrade = true;
            }
        }

        let store = Self {
            path,
            data: RwLock::new(data),
            save_lock: Mutex::new(()),
        };
        if needs_dpapi_upgrade {
            let _ = store.save_internal(false);
            encrypt_backup_token(&store.path);
        }
        store
    }

    fn save_internal(&self, backup: bool) -> Result<(), String> {
        let _guard = self.save_lock.lock();
        let mut snapshot = self.data.read().clone();
        if !snapshot.auth_token.is_empty() {
            snapshot.auth_token = system::protect_secret(&snapshot.auth_token)?;
        }
        let val = serde_json::to_value(&snapshot).map_err(|e| e.to_string())?;
        files::write_json_atomic(&self.path, &val, true, backup).map_err(|e| e.to_string())
    }

    pub fn save(&self) -> Result<(), String> {
        self.save_internal(true)
    }

    pub fn snapshot(&self) -> SettingsData {
        self.data.read().clone()
    }

    pub fn public_snapshot(&self) -> PublicSettings {
        let d = self.data.read();
        PublicSettings {
            save_dir: d.save_dir.clone(),
            temp_dir: d.temp_dir.clone(),
            workers: d.workers,
            limit_mode: d.limit_mode.clone(),
            limit_mb: d.limit_mb,
            watching: d.watching,
            by_channel: d.by_channel,
            theme: d.theme.clone(),
            notify_mode: d.notify_mode.clone(),
            has_auth_token: !d.auth_token.is_empty(),
            autostart: system::autostart_enabled(),
            system_dark: system::system_prefers_dark(),
            streamers: d.streamers.clone(),
        }
    }

    pub fn update<F>(&self, f: F) -> Result<(), String>
    where
        F: FnOnce(&mut SettingsData),
    {
        {
            let mut w = self.data.write();
            f(&mut w);
        }
        self.save()
    }

    pub fn auth_token(&self) -> String {
        self.data.read().auth_token.clone()
    }

    pub fn channel_folder(&self, login: &str, channel: &str) -> String {
        let mut should_save = false;
        let result = {
            let mut w = self.data.write();
            if login.is_empty() {
                if channel.is_empty() {
                    UNSORTED.to_string()
                } else {
                    files::safe_name(channel, None)
                }
            } else if let Some(existing) = w.folders.get(login) {
                existing.clone()
            } else {
                let mut resolved = channel.to_string();
                if resolved == login {
                    if let Some(s) = w.streamers.iter().find(|s| s.login == login && !s.name.is_empty()) {
                        resolved = s.name.clone();
                    }
                }
                let mut name = files::safe_name(
                    if resolved.is_empty() { login } else { &resolved },
                    None,
                );
                if w.folders
                    .values()
                    .any(|used| used.eq_ignore_ascii_case(&name))
                {
                    name = format!("{} ({})", name, login);
                }
                if resolved != login {
                    w.folders.insert(login.to_string(), name.clone());
                    should_save = true;
                }
                name
            }
        };
        if should_save {
            let _ = self.save();
        }
        result
    }

    pub fn mark_handled(&self, video_id: &str) {
        if video_id.is_empty() {
            return;
        }
        let changed = {
            let mut w = self.data.write();
            if !w.handled.iter().any(|x| x == video_id) {
                w.handled.push(video_id.to_string());
                if w.handled.len() > 2000 {
                    let excess = w.handled.len() - 2000;
                    w.handled.drain(0..excess);
                }
                true
            } else {
                false
            }
        };
        if changed {
            let _ = self.save();
        }
    }

    pub fn clear_live_handled(&self, login: &str) {
        let lower = login.to_lowercase();
        let exact = format!("live:{}", lower);
        let prefix = format!("live:{}:", lower);
        let changed = {
            let mut w = self.data.write();
            let before = w.handled.len();
            w.handled.retain(|item| item != &exact && !item.starts_with(&prefix));
            w.handled.len() != before
        };
        if changed {
            let _ = self.save();
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct JobView {
    pub id: u64,
    pub source: String,
    pub auto: bool,
    pub video_id: String,
    pub name: String,
    pub state: JobState,
    pub message: String,
    pub live: bool,
    pub stream_kind: String,
    pub folder: String,
    pub quality: String,
    pub duration_seconds: f64,
    pub stats: Stats,
    pub report: Option<ReportSummary>,
    pub output: String,
    pub leftover: bool,
    pub need_reanalyze: bool,
    pub notice: String,
    pub auth_needed: bool,
    pub has_work: bool,
}

/// 確認與報告視窗需要、但不必每次狀態推送都計算的資訊。
#[derive(Debug, Clone, Serialize)]
pub struct JobDetails {
    pub directory: String,
    pub free_bytes: Option<u64>,
    pub late_muted_count: usize,
    pub late_muted_ranges: Vec<(f64, f64)>,
}

#[derive(Debug, Clone, Serialize)]
pub struct AppEvent {
    pub title: String,
    pub body: String,
    pub level: String, // "info" | "error"
    pub job_id: Option<u64>,
}

#[derive(Debug, Clone, Serialize)]
pub struct AppStateSnapshot {
    pub settings: PublicSettings,
    pub jobs: Vec<JobView>,
    pub status: HashMap<String, String>,
    pub watch_error: String,
    pub game_playing: bool,
    pub current_limit_mb: f64,
    pub auth_expired: bool,
}

struct JobRecord {
    id: u64,
    source: String,
    auto: bool,
    video_id: String,
    name: String,
    state: JobState,
    message: String,
    live: bool,
    stream_kind: String,
    folder: String,
    playlist: Option<Playlist>,
    report: Option<ReportSummary>,
    work: Option<WorkFolder>,
    stats: Stats,
    output: String,
    init_files: HashMap<String, String>,
    keep_only: bool,
    leftover: bool,
    need_reanalyze: bool,
    notice: String,
    auth_needed: bool,
    low_disk_warned: bool,
    cancel: CancellationToken,
}

impl JobRecord {
    fn to_view(&self) -> JobView {
        JobView {
            id: self.id,
            source: self.source.clone(),
            auto: self.auto,
            video_id: self.video_id.clone(),
            name: self.name.clone(),
            state: self.state,
            message: self.message.clone(),
            live: self.live,
            stream_kind: self.stream_kind.clone(),
            folder: self.folder.clone(),
            quality: self
                .playlist
                .as_ref()
                .map(|p| p.quality.clone())
                .unwrap_or_default(),
            duration_seconds: self.playlist.as_ref().map(|p| p.seconds()).unwrap_or(0.0),
            stats: self.stats.clone(),
            report: self.report.clone(),
            output: self.output.clone(),
            leftover: self.leftover,
            need_reanalyze: self.need_reanalyze,
            notice: self.notice.clone(),
            auth_needed: self.auth_needed,
            has_work: self.work.is_some(),
        }
    }

    fn summary(&self) -> String {
        let Some(ref pl) = self.playlist else {
            return String::new();
        };
        let done: Vec<&Segment> = pl
            .segments
            .iter()
            .filter(|s| s.state == SegmentState::Done)
            .collect();
        let muted = done
            .iter()
            .filter(|s| s.kind() == CandidateKind::Muted)
            .count();
        let skipped = pl.segments.len().saturating_sub(done.len());
        let mut text = format!(
            "共 {} 片，原音 {}，消音版 {}",
            done.len(),
            done.len().saturating_sub(muted),
            muted
        );
        if skipped > 0 {
            text.push_str(&format!("，缺少 {}", skipped));
        }
        text
    }
}

/// 可替換的外部相依，供測試使用模擬伺服器與較短的等待時間。
pub struct ManagerOptions {
    pub endpoints: Option<(String, String)>, // (gql, usher)
    pub game: GameMonitor,
    pub temp_root: Option<PathBuf>,
    pub poll_seconds: u64,
    pub resume_retry_delays: Vec<Duration>,
}

impl Default for ManagerOptions {
    fn default() -> Self {
        Self {
            endpoints: None,
            game: GameMonitor::new(),
            temp_root: None,
            poll_seconds: 15,
            resume_retry_delays: RESUME_RETRY_DELAYS.iter().map(|&s| Duration::from_secs(s)).collect(),
        }
    }
}

pub struct Manager {
    pub settings: Arc<SettingsStore>,
    pub ffmpeg: Option<PathBuf>,
    pub client: HttpClient,
    pub twitch: TwitchClient,
    pub game: Arc<GameMonitor>,
    pub limiter: Arc<RateLimiter>,
    temp_root: Option<PathBuf>,
    poll_seconds: u64,
    resume_retry_delays: Vec<Duration>,
    auth_expired: AtomicBool,
    next_id: AtomicU64,
    jobs: Mutex<Vec<Arc<Mutex<JobRecord>>>>,
    events: Mutex<Vec<AppEvent>>,
    status: Mutex<HashMap<String, String>>,
    watch_error: Mutex<String>,
    download_active: Mutex<Option<u64>>,
    package_slot: Arc<Semaphore>,
    retry_after: Mutex<HashMap<String, Instant>>,
    restricted_channels: Mutex<HashSet<String>>,
    closing: CancellationToken,
    poll_now: Arc<Notify>,
}

impl Manager {
    pub fn new(settings: Arc<SettingsStore>, ffmpeg: Option<PathBuf>) -> Arc<Self> {
        Self::with_options(settings, ffmpeg, ManagerOptions::default())
    }

    pub fn with_options(
        settings: Arc<SettingsStore>,
        ffmpeg: Option<PathBuf>,
        options: ManagerOptions,
    ) -> Arc<Self> {
        let client = HttpClient::default_client();
        let settings_for_tok = settings.clone();
        let token_provider: TokenProvider = Arc::new(move || settings_for_tok.auth_token());
        let twitch = match options.endpoints {
            Some((gql, usher)) => TwitchClient::with_endpoints(client.clone(), gql, usher, token_provider),
            None => TwitchClient::new(client.clone(), token_provider),
        };
        let game = Arc::new(options.game);
        let settings_for_lim = settings.clone();
        let game_for_lim = game.clone();
        let limiter = Arc::new(RateLimiter::new(Arc::new(move || {
            let s = settings_for_lim.snapshot();
            let active = s.limit_mode == "manual"
                || (s.limit_mode == "game" && game_for_lim.playing());
            if active {
                s.limit_mb * 1_048_576.0
            } else {
                0.0
            }
        })));

        Arc::new(Self {
            settings,
            ffmpeg,
            client,
            twitch,
            game,
            limiter,
            temp_root: options.temp_root,
            poll_seconds: options.poll_seconds,
            resume_retry_delays: options.resume_retry_delays,
            auth_expired: AtomicBool::new(false),
            next_id: AtomicU64::new(1),
            jobs: Mutex::new(Vec::new()),
            events: Mutex::new(Vec::new()),
            status: Mutex::new(HashMap::new()),
            watch_error: Mutex::new(String::new()),
            download_active: Mutex::new(None),
            package_slot: Arc::new(Semaphore::new(1)),
            retry_after: Mutex::new(HashMap::new()),
            restricted_channels: Mutex::new(HashSet::new()),
            closing: CancellationToken::new(),
            poll_now: Arc::new(Notify::new()),
        })
    }

    pub fn snapshot(&self) -> AppStateSnapshot {
        let jobs = self
            .jobs
            .lock()
            .iter()
            .map(|j| j.lock().to_view())
            .collect();
        let playing = self.game.playing();
        let s = self.settings.snapshot();
        let limit_active = s.limit_mode == "manual" || (s.limit_mode == "game" && playing);
        AppStateSnapshot {
            settings: self.settings.public_snapshot(),
            jobs,
            status: self.status.lock().clone(),
            watch_error: self.watch_error.lock().clone(),
            game_playing: playing,
            current_limit_mb: if limit_active { s.limit_mb } else { 0.0 },
            auth_expired: self.auth_expired.load(Ordering::Relaxed) && !s.auth_token.is_empty(),
        }
    }

    pub fn drain_events(&self) -> Vec<AppEvent> {
        std::mem::take(&mut *self.events.lock())
    }

    pub fn has_active_jobs(&self) -> bool {
        self.jobs.lock().iter().any(|j| j.lock().state.is_active())
    }

    pub fn notify(&self, title: impl Into<String>, body: impl Into<String>, job_id: Option<u64>, level: &str) {
        self.events.lock().push(AppEvent {
            title: title.into(),
            body: body.into(),
            level: level.to_string(),
            job_id,
        });
    }

    fn find_job(&self, job_id: u64) -> Option<Arc<Mutex<JobRecord>>> {
        self.jobs
            .lock()
            .iter()
            .find(|j| j.lock().id == job_id)
            .cloned()
    }

    /// 在背景執行任務。介面命令不在 tokio 執行環境內，必須經由 tauri 的執行環境啟動；
    /// 程式錯誤 (panic) 也要顯示在任務上，不能讓任務無聲消失。
    fn spawn_job<F>(self: &Arc<Self>, rec: Arc<Mutex<JobRecord>>, task: F)
    where
        F: std::future::Future<Output = ()> + Send + 'static,
    {
        let mgr = self.clone();
        tauri::async_runtime::spawn(async move {
            let Err(error) = tokio::spawn(task).await else {
                return;
            };
            let job_id = rec.lock().id;
            {
                let mut active = mgr.download_active.lock();
                if *active == Some(job_id) {
                    *active = None;
                }
            }
            mgr.fail_job(&rec, format!("程式錯誤: {error}"));
        });
    }

    pub fn add(self: &Arc<Self>, source: String, auto: bool, video_id: String, name: String, live: bool) -> u64 {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let rec = Arc::new(Mutex::new(JobRecord {
            id,
            source,
            auto,
            video_id,
            name,
            state: JobState::Waiting,
            message: String::new(),
            live,
            stream_kind: String::new(),
            folder: String::new(),
            playlist: None,
            report: None,
            work: None,
            stats: Stats::default(),
            output: String::new(),
            init_files: HashMap::new(),
            keep_only: false,
            leftover: false,
            need_reanalyze: false,
            notice: String::new(),
            auth_needed: false,
            low_disk_warned: false,
            cancel: CancellationToken::new(),
        }));
        self.jobs.lock().push(rec.clone());
        self.spawn_job(rec.clone(), self.clone().analyze_then_run(rec));
        id
    }

    pub fn confirm(self: &Arc<Self>, job_id: u64, name: String) -> Result<(), String> {
        let Some(rec) = self.find_job(job_id) else {
            return Err("找不到任務".to_string());
        };
        {
            let mut j = rec.lock();
            if j.state != JobState::Confirm {
                return Err("此任務不在確認狀態".to_string());
            }
            let fallback = j.name.clone();
            j.name = files::safe_name(&name, Some(&fallback));
            j.cancel = CancellationToken::new();
            j.state = JobState::Waiting;
            j.message.clear();
        }
        self.spawn_job(rec.clone(), self.clone().run_job(rec));
        Ok(())
    }

    pub fn request_stop(&self, job_id: u64) {
        if let Some(rec) = self.find_job(job_id) {
            let j = rec.lock();
            if j.state.is_active() && j.state != JobState::Packaging {
                j.cancel.cancel();
            }
        }
    }

    pub fn resume(self: &Arc<Self>, job_id: u64, keep_only: bool) -> Result<(), String> {
        let Some(rec) = self.find_job(job_id) else {
            return Err("找不到任務".to_string());
        };
        enum Mode {
            Run,
            ResumeLeftover,
            AnalyzeThenRun,
        }
        let mode = {
            let mut j = rec.lock();
            if !matches!(j.state, JobState::Paused | JobState::Error) {
                return Ok(());
            }
            j.cancel = CancellationToken::new();
            j.state = JobState::Waiting;
            j.message.clear();
            j.keep_only = keep_only || j.leftover;
            if j.keep_only {
                Mode::Run
            } else if j.need_reanalyze {
                Mode::ResumeLeftover
            } else {
                if let Some(ref mut pl) = j.playlist {
                    for seg in &mut pl.segments {
                        if seg.state == SegmentState::Lost {
                            seg.choice = 0;
                            seg.downgraded = false;
                        }
                        if matches!(seg.state, SegmentState::Lost | SegmentState::Failed) {
                            seg.state = SegmentState::Unknown;
                        }
                    }
                    Mode::Run
                } else {
                    Mode::AnalyzeThenRun
                }
            }
        };
        let mgr = self.clone();
        self.spawn_job(rec.clone(), async move {
            match mode {
                Mode::Run => mgr.run_job(rec).await,
                Mode::ResumeLeftover => mgr.resume_leftover(rec).await,
                Mode::AnalyzeThenRun => mgr.analyze_then_run(rec).await,
            }
        });
        Ok(())
    }

    pub fn discard(&self, job_id: u64) -> Result<bool, String> {
        let Some(rec) = self.find_job(job_id) else {
            return Ok(false);
        };
        let (auto, video_id, work) = {
            let mut j = rec.lock();
            if j.state.is_active() {
                return Ok(false);
            }
            (j.auto, j.video_id.clone(), j.work.take())
        };
        // 刪除大量分片可能要幾秒，期間不能持有任務鎖，否則狀態推送會停住
        if let Some(mut work) = work {
            if !work.remove() {
                let mut j = rec.lock();
                j.message = format!("部分暫存檔無法刪除: {}", work.path.display());
                j.work = Some(work);
                return Ok(false);
            }
        }
        if auto && !video_id.is_empty() {
            self.settings.mark_handled(&video_id);
        }
        self.jobs.lock().retain(|j| j.lock().id != job_id);
        Ok(true)
    }

    /// 從清單移除已完成的任務，影片檔不受影響。
    pub fn clear_done(&self) {
        self.jobs.lock().retain(|j| j.lock().state != JobState::Done);
    }

    fn output_dir(&self, folder: &str) -> PathBuf {
        let s = self.settings.snapshot();
        let base = PathBuf::from(&s.save_dir);
        if s.by_channel {
            base.join(if folder.is_empty() { UNSORTED } else { folder })
        } else {
            base
        }
    }

    pub fn job_details(&self, job_id: u64) -> Option<JobDetails> {
        let rec = self.find_job(job_id)?;
        let j = rec.lock();
        let late: Vec<&Segment> = j
            .playlist
            .iter()
            .flat_map(|p| &p.segments)
            .filter(|s| s.downgraded && s.state == SegmentState::Done)
            .collect();
        Some(JobDetails {
            directory: self.output_dir(&j.folder).to_string_lossy().to_string(),
            free_bytes: files::free_bytes(Path::new(&self.settings.snapshot().save_dir)),
            late_muted_count: late.len(),
            late_muted_ranges: pl::time_ranges(&late),
        })
    }

    pub fn move_jobs(&self, job_ids: &[u64], delta: i32) -> bool {
        if job_ids.is_empty() || (delta != -1 && delta != 1) {
            return false;
        }
        let targets: HashSet<u64> = job_ids.iter().copied().collect();
        let mut list = self.jobs.lock();
        if list.len() < 2 {
            return false;
        }
        let mut moved = false;
        if delta < 0 {
            for idx in 1..list.len() {
                let cur_id = list[idx].lock().id;
                let prev_id = list[idx - 1].lock().id;
                if targets.contains(&cur_id) && !targets.contains(&prev_id) {
                    list.swap(idx, idx - 1);
                    moved = true;
                }
            }
        } else {
            for idx in (0..list.len() - 1).rev() {
                let cur_id = list[idx].lock().id;
                let next_id = list[idx + 1].lock().id;
                if targets.contains(&cur_id) && !targets.contains(&next_id) {
                    list.swap(idx, idx + 1);
                    moved = true;
                }
            }
        }
        moved
    }

    pub fn load_leftovers(self: &Arc<Self>, auto_resume: bool) {
        let s = self.settings.snapshot();
        let roots = match self.temp_root {
            Some(ref root) => vec![root.clone()],
            None => {
                let mut roots = files::temp_roots(Path::new(&s.save_dir));
                if !s.temp_dir.is_empty() {
                    roots.insert(0, PathBuf::from(&s.temp_dir));
                }
                roots
            }
        };

        for mut work in files::find_leftovers(&roots) {
            let info = work.read_info();
            let source = info
                .get("source")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let video_id = info
                .get("video_id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let resumable = !source.is_empty() && identify(&source).is_some();

            let mut valid_names = Vec::new();
            for fname in work.segment_files() {
                let fpath = work.path.join(&fname);
                if files::is_valid_segment(&fpath) {
                    valid_names.push(fname);
                } else {
                    logs::warn("livekeeper.jobs", &format!("Removing corrupt leftover segment: {}", fpath.display()));
                    let _ = fs::remove_file(&fpath);
                }
            }
            if valid_names.is_empty() && !resumable {
                logs::info("livekeeper.jobs", &format!("Removing empty non-resumable leftover folder: {}", work.path.display()));
                work.remove();
                continue;
            }

            let work_name = work.name();
            let mut folder = work.folder_name();
            if !folder.is_empty() && !s.folders.values().any(|v| v == &folder) {
                let lower = folder.to_lowercase();
                folder = self.settings.channel_folder(&lower, &lower);
            }

            let mut stream_kind = info
                .get("stream_kind")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if stream_kind.is_empty() {
                if video_id.starts_with("live:") {
                    stream_kind = "hls".to_string();
                } else if !video_id.is_empty() && video_id.chars().all(|c| c.is_ascii_digit()) {
                    stream_kind = "vod".to_string();
                }
            }

            let init_path = work.path.join("init_0.mp4");
            let has_init = init_path.is_file() && files::is_valid_segment(&init_path);
            if init_path.is_file() && !has_init {
                let _ = fs::remove_file(&init_path);
            }
            let mut init_files = HashMap::new();
            if has_init {
                init_files.insert("init".to_string(), "init_0.mp4".to_string());
            }

            let mut segments = Vec::with_capacity(valid_names.len());
            let mut total_bytes = 0u64;
            for n in &valid_names {
                let idx = n[4..10].parse::<usize>().unwrap_or(0);
                let size = fs::metadata(work.path.join(n)).map(|m| m.len()).unwrap_or(0);
                total_bytes += size;
                segments.push(Segment {
                    index: idx,
                    start: 0.0,
                    duration: if has_init { 10.0 } else { 0.0 },
                    url: String::new(),
                    mark: String::new(),
                    candidates: vec![(CandidateKind::Plain, String::new())],
                    init_url: if has_init { "init".to_string() } else { String::new() },
                    choice: 0,
                    state: SegmentState::Done,
                    size,
                    file: n.clone(),
                    downgraded: false,
                });
            }

            let done_count = segments.len();
            let id = self.next_id.fetch_add(1, Ordering::Relaxed);
            let rec = Arc::new(Mutex::new(JobRecord {
                id,
                source,
                auto: info.get("auto").and_then(|v| v.as_bool()).unwrap_or(false),
                video_id,
                name: work_name.clone(),
                state: JobState::Paused,
                message: if resumable {
                    if auto_resume {
                        "正在恢復上次未完成的下載…".to_string()
                    } else {
                        "上次未完成的下載，可按「繼續」自動續傳，或保留合併／刪除".to_string()
                    }
                } else {
                    "上次未完成的下載，可保留合併或刪除".to_string()
                },
                live: info.get("live").and_then(|v| v.as_bool()).unwrap_or(false),
                stream_kind,
                folder,
                playlist: Some(Playlist {
                    url: String::new(),
                    segments,
                    ended: true,
                    ..Default::default()
                }),
                report: None,
                work: Some(work),
                stats: Stats {
                    bytes: total_bytes,
                    done: done_count,
                    total: done_count,
                    ..Default::default()
                },
                output: String::new(),
                init_files,
                keep_only: false,
                leftover: !resumable,
                need_reanalyze: resumable,
                notice: String::new(),
                auth_needed: false,
                low_disk_warned: false,
                cancel: CancellationToken::new(),
            }));

            logs::info(
                "livekeeper.jobs",
                &format!("Loaded leftover job {} (resumable={}, valid_segments={})", work_name, resumable, done_count),
            );
            self.jobs.lock().push(rec.clone());
            if resumable && auto_resume {
                self.spawn_job(rec.clone(), self.clone().resume_leftover(rec));
            }
        }
    }

    pub fn start_watching(self: &Arc<Self>) {
        tauri::async_runtime::spawn(self.clone().watch_loop());
    }

    pub fn poll_soon(&self) {
        self.poll_now.notify_one();
    }

    pub fn on_auth_changed(&self) {
        self.restricted_channels.lock().clear();
        self.retry_after.lock().clear();
        self.auth_expired.store(false, Ordering::Relaxed);
        self.poll_soon();
    }

    /// 啟動時確認已儲存的 auth-token 是否仍有效。連線失敗時不下結論。
    pub async fn check_saved_auth(&self) {
        let token = self.settings.auth_token();
        if token.is_empty() || !matches!(self.twitch.whoami(Some(&token)).await, Ok(None)) {
            return;
        }
        if self.settings.auth_token() == token {
            self.auth_expired.store(true, Ordering::Relaxed);
            self.notify(
                "Twitch 授權已過期",
                "訂閱帳號 auth-token 已失效，請點「帳號授權」重新設定。",
                None,
                "error",
            );
        }
    }

    /// 開關監看並重設狀態文字，避免顯示關閉前的舊狀態。
    pub fn set_watching(&self, watching: bool) -> Result<(), String> {
        let saved = self.settings.update(|s| s.watching = watching);
        self.status.lock().clear();
        self.poll_soon();
        saved
    }

    pub fn forget_streamer(&self, login: &str) {
        self.status.lock().remove(login);
        self.forget_live(login);
    }

    pub fn forget_live(&self, login: &str) {
        let lower = login.to_lowercase();
        let exact = format!("live:{}", lower);
        let prefix = format!("live:{}:", lower);
        self.settings.clear_live_handled(&lower);
        self.retry_after
            .lock()
            .retain(|k, _| k != &exact && !k.starts_with(&prefix));
    }

    pub fn is_closing(&self) -> bool {
        self.closing.is_cancelled()
    }

    /// 停止全部任務並最多等 5 秒，讓下載收尾、ffmpeg 結束並清掉半成品。
    /// 已下載的分片保留在暫存，下次啟動可續傳或合併。
    pub async fn shutdown(&self) {
        self.closing.cancel();
        self.poll_now.notify_waiters();
        let list = self.jobs.lock().clone();
        for rec in &list {
            rec.lock().cancel.cancel();
        }
        let deadline = Instant::now() + Duration::from_secs(5);
        while self.has_active_jobs() && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        for rec in list {
            if let Some(ref mut work) = rec.lock().work {
                work.release();
            }
        }
    }

    async fn watch_loop(self: Arc<Self>) {
        while !self.closing.is_cancelled() {
            let s = self.settings.snapshot();
            if s.watching && !s.streamers.is_empty() {
                match self.check_streamers().await {
                    Ok(()) => self.watch_error.lock().clear(),
                    Err(e) => {
                        *self.watch_error.lock() = format!("查詢直播狀態失敗: {}", e);
                        logs::warn("livekeeper.jobs", &format!("Watcher check failed: {}", e));
                    }
                }
            }
            tokio::select! {
                _ = self.closing.cancelled() => break,
                _ = self.poll_now.notified() => {}
                _ = tokio::time::sleep(Duration::from_secs(self.poll_seconds)) => {}
            }
        }
    }

    pub async fn check_streamers(self: &Arc<Self>) -> Result<(), String> {
        let streamers = self.settings.snapshot().streamers;
        if streamers.is_empty() {
            return Ok(());
        }
        let logins: Vec<String> = streamers.iter().map(|s| s.login.clone()).collect();
        let channels = self
            .twitch
            .channels(&logins)
            .await
            .map_err(|e| e.to_string())?;

        let mut name_updates: HashMap<String, String> = HashMap::new();
        for ch in channels {
            let Some(st) = streamers.iter().find(|s| s.login == ch.login) else {
                continue;
            };
            if !ch.name.is_empty() && ch.name != st.name {
                name_updates.insert(ch.login.clone(), ch.name.clone());
            }
            let recording = ch.videos.iter().find(|v| v.recording);
            {
                let mut status_map = self.status.lock();
                if !ch.online {
                    self.restricted_channels.lock().remove(&ch.login);
                    status_map.insert(ch.login.clone(), "離線".to_string());
                } else if recording.is_some() && self.restricted_channels.lock().contains(&ch.login) {
                    status_map.insert(
                        ch.login.clone(),
                        "● 直播中 (訂閱限定 VOD，改即時串流)".to_string(),
                    );
                } else if recording.is_some() {
                    status_map.insert(ch.login.clone(), "● 直播中".to_string());
                } else {
                    status_map.insert(ch.login.clone(), "● 直播中 (即時串流，無 VOD)".to_string());
                }
            }

            if st.record && ch.online {
                if let Some(rec_vid) = recording {
                    self.auto_add(&rec_vid.id, true, &ch.login);
                } else {
                    let live_id = if !ch.stream_id.is_empty() {
                        format!("live:{}:{}", ch.login, ch.stream_id)
                    } else {
                        format!("live:{}", ch.login)
                    };
                    self.auto_add_live(&ch.login, &live_id, &ch.name);
                }
            }
            if st.vod {
                let since = DateTime::parse_from_rfc3339(&st.since)
                    .map(|dt| dt.with_timezone(&Utc))
                    .unwrap_or_else(|_| Utc::now());
                for vid in &ch.videos {
                    if !vid.recording && vid.ended > since {
                        self.auto_add(&vid.id, false, "");
                    }
                }
            }
        }

        if !name_updates.is_empty() {
            let _ = self.settings.update(|s| {
                for st in &mut s.streamers {
                    if let Some(new_name) = name_updates.get(&st.login) {
                        st.name = new_name.clone();
                    }
                }
            });
        }
        Ok(())
    }

    fn auto_add(self: &Arc<Self>, video_id: &str, live: bool, login: &str) {
        if self.settings.snapshot().handled.iter().any(|x| x == video_id) {
            return;
        }
        if let Some(until) = self.retry_after.lock().get(video_id) {
            if Instant::now() < *until {
                return;
            }
        }
        {
            let mut list = self.jobs.lock();
            let active_or_held = list.iter().any(|j| {
                let g = j.lock();
                g.video_id == video_id && (g.state != JobState::Error || g.work.is_some())
            });
            if active_or_held {
                return;
            }
            list.retain(|j| j.lock().video_id != video_id);
        }
        let source = if live && !login.is_empty() {
            format!("https://www.twitch.tv/{}", login)
        } else {
            format!("https://www.twitch.tv/videos/{}", video_id)
        };
        self.add(source, true, video_id.to_string(), String::new(), live);
    }

    fn auto_add_live(self: &Arc<Self>, login: &str, live_id: &str, name: &str) {
        if self.settings.snapshot().handled.iter().any(|x| x == live_id) {
            return;
        }
        if let Some(until) = self.retry_after.lock().get(live_id) {
            if Instant::now() < *until {
                return;
            }
        }
        {
            let mut list = self.jobs.lock();
            let active_or_held = list.iter().any(|j| {
                let g = j.lock();
                g.video_id == live_id && (g.state != JobState::Error || g.work.is_some())
            });
            if active_or_held {
                return;
            }
            list.retain(|j| j.lock().video_id != live_id);
        }
        let id = self.add(
            format!("https://www.twitch.tv/{}", login),
            true,
            live_id.to_string(),
            String::new(),
            true,
        );
        let display = if name.is_empty() { login } else { name };
        self.notify(
            "即時串流錄製（無 VOD）",
            format!(
                "{} 未開啟 VOD 自動存檔，已改從現在開始錄製，無法回抓開台前的內容。",
                display
            ),
            Some(id),
            "info",
        );
    }

    fn fail_job(&self, rec: &Arc<Mutex<JobRecord>>, msg: String) {
        let (id, name, source, auto, video_id) = {
            let mut j = rec.lock();
            j.message = msg.clone();
            j.state = JobState::Error;
            (j.id, j.name.clone(), j.source.clone(), j.auto, j.video_id.clone())
        };
        let label = if name.is_empty() { source } else { name };
        logs::error("livekeeper.jobs", &format!("Job failed [{}]: {}", label, msg));
        let repeated = auto && self.retry_after.lock().contains_key(&video_id);
        if auto && !video_id.is_empty() {
            self.retry_after
                .lock()
                .insert(video_id, Instant::now() + Duration::from_secs(600));
        }
        if !repeated {
            self.notify("任務失敗", format!("{}\n{}", label, msg), Some(id), "error");
        }
    }

    async fn resolve_source(
        &self,
        rec: &Arc<Mutex<JobRecord>>,
        resuming: bool,
        cancel: &CancellationToken,
    ) -> Result<(Playlist, VideoInfo), String> {
        let (source, video_id, prev_stream_kind) = {
            let mut j = rec.lock();
            j.notice.clear();
            j.auth_needed = false;
            (j.source.clone(), j.video_id.clone(), j.stream_kind.clone())
        };

        let Some(kind) = identify(&source) else {
            return Err("無法辨識的網址。可用: .m3u8 網址、twitch.tv/videos/編號、twitch.tv/頻道".to_string());
        };

        let mut fell_back = false;
        let mut used_video_id = false;
        let (mut url, mut info_opt): (String, Option<VideoInfo>);

        let is_numeric_vid = !video_id.is_empty() && video_id.chars().all(|c| c.is_ascii_digit());
        if resuming && is_numeric_vid && prev_stream_kind != "hls" {
            match self.twitch.video(&video_id).await {
                Ok((u, i)) => {
                    url = u;
                    info_opt = Some(i);
                    used_video_id = true;
                }
                Err(TwitchError::RestrictedVod(msg)) => {
                    if let SourceKind::Channel(ref login) = kind {
                        fell_back = true;
                        let (u, i) = self.twitch.stream(login).await.map_err(|e| e.to_string())?;
                        url = u;
                        info_opt = Some(i);
                    } else {
                        rec.lock().auth_needed = true;
                        return Err(msg);
                    }
                }
                Err(e) => return Err(e.to_string()),
            }
        } else {
            match &kind {
                SourceKind::Video(vid) => match self.twitch.video(vid).await {
                    Ok((u, i)) => {
                        url = u;
                        info_opt = Some(i);
                        rec.lock().video_id = vid.clone();
                    }
                    Err(TwitchError::RestrictedVod(msg)) => {
                        rec.lock().auth_needed = true;
                        return Err(msg);
                    }
                    Err(e) => return Err(e.to_string()),
                },
                SourceKind::Channel(login) => {
                    let (u, i) = self.twitch.live(login).await.map_err(|e| e.to_string())?;
                    url = u;
                    info_opt = Some(i);
                }
                SourceKind::M3u8(m3u8) => {
                    url = m3u8.clone();
                    info_opt = None;
                }
            }
        }

        if !used_video_id {
            if let SourceKind::Channel(_) = kind {
                if info_opt.as_ref().map(|i| i.sub_only_vod).unwrap_or(false) {
                    fell_back = true;
                }
            }
        }

        let mut playlist = match pl::fetch(&self.client, &url, 0).await {
            Ok(p) => p,
            Err(pl::PlaylistError::Net(NetError::HttpStatus { status: 403, .. })) => {
                if let SourceKind::Channel(ref login) = kind {
                    fell_back = true;
                    let (u, i) = self.twitch.stream(login).await.map_err(|e| e.to_string())?;
                    url = u;
                    info_opt = Some(i);
                    pl::fetch(&self.client, &url, 0)
                        .await
                        .map_err(|e| e.to_string())?
                } else {
                    return Err("播放清單存取被拒 (403)".to_string());
                }
            }
            Err(e) => return Err(e.to_string()),
        };

        if let SourceKind::Channel(ref login) = kind {
            if fell_back {
                self.restricted_channels.lock().insert(login.clone());
                self.status.lock().insert(
                    login.clone(),
                    "● 直播中 (訂閱限定 VOD，改即時串流)".to_string(),
                );
                rec.lock().notice = "此台 VOD 為訂閱者限定，已自動改錄公開即時串流（可點下方「帳號授權…」設定訂閱帳號以回抓開台前片段）".to_string();
            } else {
                self.restricted_channels.lock().remove(login);
            }
        }

        let info = match info_opt {
            Some(i) => i,
            None => self.twitch.describe(&playlist.url).await,
        };

        {
            let mut j = rec.lock();
            if j.video_id.is_empty() && !info.vod_id.is_empty() {
                j.video_id = info.vod_id.clone();
            }
            let is_hls = info.is_live_hls || fell_back || j.video_id.starts_with("live:");
            playlist.is_live_hls = is_hls;
            j.stream_kind = if is_hls {
                "hls".to_string()
            } else if matches!(kind, SourceKind::Video(_) | SourceKind::Channel(_)) {
                "vod".to_string()
            } else {
                "m3u8".to_string()
            };
        }

        pl::inherit_query_if_needed(&self.client, &mut playlist, cancel).await;
        Ok((playlist, info))
    }

    async fn analyze_then_run(self: Arc<Self>, rec: Arc<Mutex<JobRecord>>) {
        let (auto, cancel) = {
            let mut j = rec.lock();
            j.state = JobState::Analyzing;
            (j.auto, j.cancel.clone())
        };

        let (mut playlist, info) = match self.resolve_source(&rec, false, &cancel).await {
            Ok(res) => res,
            Err(err) => {
                self.fail_job(&rec, err);
                return;
            }
        };

        let folder = self.settings.channel_folder(&info.login, &info.channel);
        {
            let mut j = rec.lock();
            j.live = !playlist.ended;
            if j.name.is_empty() {
                j.name = files::safe_name(&info.file_name(), None);
            }
            j.folder = folder;
        }

        let rec_prog = rec.clone();
        let workers = if auto { 8 } else { 32 };
        let ok = pl::probe_all(
            &self.client,
            &mut playlist.segments,
            &cancel,
            workers,
            move |done, total| {
                let mut j = rec_prog.lock();
                j.stats = Stats {
                    done,
                    total,
                    percent: 100.0 * done as f64 / total.max(1) as f64,
                    ..Default::default()
                };
            },
            0.5,
        )
        .await;

        if !ok {
            let mut j = rec.lock();
            j.playlist = None;
            j.state = JobState::Paused;
            j.message = "已取消分析".to_string();
            return;
        }

        let report = pl::make_report(&playlist.segments);
        if report.missing_count == report.total {
            self.fail_job(&rec, "所有片段都無法取得 (403/404)，網址可能已過期或影片已被刪除".to_string());
            return;
        }
        if report.unknown == report.total {
            self.fail_job(&rec, "所有片段都連線失敗，請檢查網路".to_string());
            return;
        }

        {
            let mut j = rec.lock();
            let total = playlist.segments.len();
            j.playlist = Some(playlist);
            j.report = Some(report);
            j.stats = Stats {
                total,
                ..Default::default()
            };
        }

        if auto {
            self.run_job(rec).await;
        } else {
            rec.lock().state = JobState::Confirm;
        }
    }

    async fn resume_leftover(self: Arc<Self>, rec: Arc<Mutex<JobRecord>>) {
        let (existing, saved_playlist, prev_stream_kind, auto, cancel) = {
            let j = rec.lock();
            let existing: HashMap<usize, Segment> = j
                .playlist
                .as_ref()
                .map(|p| {
                    p.segments
                        .iter()
                        .filter(|s| s.state == SegmentState::Done)
                        .map(|s| (s.index, s.clone()))
                        .collect()
                })
                .unwrap_or_default();
            (
                existing,
                j.playlist.clone(),
                j.stream_kind.clone(),
                j.auto,
                j.cancel.clone(),
            )
        };
        let existing_bytes: u64 = existing.values().map(|s| s.size).sum();

        for attempt in 0..=self.resume_retry_delays.len() {
            {
                let mut j = rec.lock();
                j.state = JobState::Analyzing;
                j.message = "正在恢復上次未完成的下載…".to_string();
            }

            match self.resolve_source(&rec, true, &cancel).await {
                Ok((mut playlist, info)) => {
                    if rec.lock().folder.is_empty() && (!info.login.is_empty() || !info.channel.is_empty()) {
                        let f = self.settings.channel_folder(&info.login, &info.channel);
                        rec.lock().folder = f;
                    }

                    let mut pending_indices = Vec::new();
                    if (playlist.is_live_hls || prev_stream_kind == "hls")
                        && !playlist.ended
                        && !existing.is_empty()
                    {
                        let mut kept: Vec<Segment> = existing.values().cloned().collect();
                        kept.sort_by_key(|s| s.index);
                        let next_index = kept.last().map(|s| s.index + 1).unwrap_or(0);
                        for (offset, seg) in playlist.segments.iter_mut().enumerate() {
                            seg.index = next_index + offset;
                        }
                        let start = kept.len();
                        kept.extend(playlist.segments);
                        playlist.segments = kept;
                        for i in start..playlist.segments.len() {
                            pending_indices.push(i);
                        }
                    } else {
                        for (i, seg) in playlist.segments.iter_mut().enumerate() {
                            if let Some(done) = existing.get(&seg.index) {
                                seg.state = SegmentState::Done;
                                seg.file = done.file.clone();
                                seg.size = done.size;
                            } else {
                                pending_indices.push(i);
                            }
                        }
                    }

                    if !pending_indices.is_empty() {
                        let mut pending: Vec<Segment> =
                            pending_indices.iter().map(|&i| playlist.segments[i].clone()).collect();
                        let existing_len = existing.len();
                        let rec_prog = rec.clone();
                        let ok = pl::probe_all(
                            &self.client,
                            &mut pending,
                            &cancel,
                            if auto { 8 } else { 32 },
                            move |done_count, total_count| {
                                let done_total = existing_len + done_count;
                                let all_total = (existing_len + total_count).max(1);
                                rec_prog.lock().stats = Stats {
                                    bytes: existing_bytes,
                                    done: done_total,
                                    total: all_total,
                                    percent: 100.0 * done_total as f64 / all_total as f64,
                                    ..Default::default()
                                };
                            },
                            0.5,
                        )
                        .await;
                        if !ok {
                            let mut j = rec.lock();
                            j.playlist = saved_playlist;
                            j.need_reanalyze = true;
                            j.state = JobState::Paused;
                            j.message = "已取消恢復下載，可按「繼續」重試或「保留並合併」".to_string();
                            return;
                        }
                        for (idx, seg) in pending_indices.into_iter().zip(pending) {
                            playlist.segments[idx] = seg;
                        }
                    }

                    let done_now = playlist
                        .segments
                        .iter()
                        .filter(|s| s.state == SegmentState::Done)
                        .count();
                    let total_now = playlist.segments.len();
                    let report = pl::make_report(&playlist.segments);
                    let live = !playlist.ended;
                    {
                        let mut j = rec.lock();
                        j.stats = Stats {
                            bytes: existing_bytes,
                            done: done_now,
                            total: total_now,
                            percent: if total_now > 0 {
                                100.0 * done_now as f64 / total_now as f64
                            } else {
                                100.0
                            },
                            ..Default::default()
                        };
                        j.playlist = Some(playlist);
                        j.live = live;
                        j.report = Some(report);
                        j.need_reanalyze = false;
                        let folder = j.folder.clone();
                        let video_id = j.video_id.clone();
                        let sk = j.stream_kind.clone();
                        if let Some(ref work) = j.work {
                            let mut fields = Map::new();
                            fields.insert("live".into(), Value::Bool(live));
                            fields.insert("folder".into(), Value::String(folder));
                            fields.insert("video_id".into(), Value::String(video_id));
                            fields.insert("stream_kind".into(), Value::String(sk));
                            work.update_info(fields);
                        }
                    }
                    break;
                }
                Err(err) => {
                    let transient = err.contains("網路錯誤") || err.contains("HTTP 錯誤 5");
                    if transient && attempt < self.resume_retry_delays.len() && !self.closing.is_cancelled() {
                        let delay = self.resume_retry_delays[attempt];
                        {
                            let mut j = rec.lock();
                            j.state = JobState::Waiting;
                            j.message = format!("等待網路連線，稍後自動重試續傳… ({})", err);
                        }
                        tokio::select! {
                            _ = cancel.cancelled() => {
                                let mut j = rec.lock();
                                j.playlist = saved_playlist;
                                j.need_reanalyze = true;
                                j.state = JobState::Paused;
                                j.message = "已取消恢復下載，可按「繼續」重試或「保留並合併」".to_string();
                                return;
                            }
                            _ = tokio::time::sleep(delay) => continue,
                        }
                    }
                    {
                        let mut j = rec.lock();
                        j.playlist = saved_playlist;
                        j.need_reanalyze = true;
                    }
                    self.fail_job(
                        &rec,
                        format!("自動續傳失敗 (可按「繼續」重試，或「保留並合併」): {}", err),
                    );
                    return;
                }
            }
        }

        self.run_job(rec).await;
    }

    fn try_acquire_download_slot(&self, job_id: u64) -> bool {
        let mut active = self.download_active.lock();
        if active.is_some() {
            return false;
        }
        let list = self.jobs.lock();
        let first_waiting = list.iter().find_map(|j| {
            let g = j.lock();
            (g.state == JobState::Waiting && !g.live).then_some(g.id)
        });
        if let Some(first) = first_waiting {
            if first != job_id {
                return false;
            }
        }
        *active = Some(job_id);
        true
    }

    async fn run_job(self: Arc<Self>, rec: Arc<Mutex<JobRecord>>) {
        let (job_id, keep_only, live, cancel) = {
            let j = rec.lock();
            (j.id, j.keep_only, j.live, j.cancel.clone())
        };
        if keep_only {
            self.package_job(rec).await;
            return;
        }
        if live {
            if self.download_job(&rec).await {
                self.package_job(rec).await;
            }
            return;
        }

        rec.lock().state = JobState::Waiting;
        while !self.try_acquire_download_slot(job_id) {
            if cancel.is_cancelled() {
                let mut j = rec.lock();
                j.state = JobState::Paused;
                j.message = StopReason::Aborted.message().to_string();
                return;
            }
            tokio::select! {
                _ = cancel.cancelled() => {
                    let mut j = rec.lock();
                    j.state = JobState::Paused;
                    j.message = StopReason::Aborted.message().to_string();
                    return;
                }
                _ = tokio::time::sleep(Duration::from_millis(250)) => {}
            }
        }

        let proceed = self.download_job(&rec).await;
        {
            let mut active = self.download_active.lock();
            if *active == Some(job_id) {
                *active = None;
            }
        }
        if proceed {
            self.package_job(rec).await;
        }
    }

    fn live_poll_interval(pl: &Playlist, auto: bool) -> f64 {
        if pl.is_live_hls {
            let target = if pl.target_duration > 0.0 {
                pl.target_duration
            } else {
                pl.segments.last().map(|s| s.duration).unwrap_or(2.0)
            };
            (target * 0.75).clamp(1.5, 4.0)
        } else if auto {
            30.0
        } else {
            10.0
        }
    }

    async fn refresh_live_url(&self, rec: &Arc<Mutex<JobRecord>>, cancel: &CancellationToken) -> RefreshOutcome {
        match self.resolve_source(rec, true, cancel).await {
            Ok((fresh_pl, _)) => {
                let mut j = rec.lock();
                if let Some(ref mut pl) = j.playlist {
                    pl.inherited_query = fresh_pl.inherited_query.clone();
                    pl.is_live_hls = fresh_pl.is_live_hls;
                    if fresh_pl.target_duration > 0.0 {
                        pl.target_duration = fresh_pl.target_duration;
                    }
                }
                RefreshOutcome::NewUrl {
                    url: fresh_pl.url,
                    inherited_query: fresh_pl.inherited_query,
                }
            }
            Err(err) => {
                if err.contains("沒有開台") || err.contains("找不到") {
                    RefreshOutcome::Ended
                } else {
                    RefreshOutcome::Unknown
                }
            }
        }
    }

    async fn download_job(self: &Arc<Self>, rec: &Arc<Mutex<JobRecord>>) -> bool {
        let s = self.settings.snapshot();
        if let Err(e) = fs::create_dir_all(&s.save_dir) {
            self.fail_job(
                rec,
                format!("無法使用儲存位置 {}，請確認磁碟已接上後按「繼續」({})", s.save_dir, e),
            );
            return false;
        }

        // 建立或取得 WorkFolder
        let work_path = {
            let mut j = rec.lock();
            if j.work.is_none() {
                let est = j.report.as_ref().map(|r| r.bytes).unwrap_or(0);
                let needed = if j.live {
                    est * 3 / 2 + 30 * 1024 * 1024 * 1024
                } else {
                    est
                };
                let root = if let Some(ref root) = self.temp_root {
                    root.clone()
                } else if !s.temp_dir.is_empty() {
                    PathBuf::from(&s.temp_dir)
                } else {
                    files::choose_temp_root(Path::new(&s.save_dir), needed)
                };
                if let Err(e) = fs::create_dir_all(&root) {
                    drop(j);
                    self.fail_job(rec, format!("無法建立暫存目錄 {}: {}", root.display(), e));
                    return false;
                }
                let mut extra = Map::new();
                extra.insert("source".into(), Value::String(j.source.clone()));
                extra.insert("video_id".into(), Value::String(j.video_id.clone()));
                extra.insert("auto".into(), Value::Bool(j.auto));
                extra.insert("live".into(), Value::Bool(j.live));
                extra.insert("stream_kind".into(), Value::String(j.stream_kind.clone()));
                match WorkFolder::create(&root, &j.name, &j.folder, extra) {
                    Ok(wf) => j.work = Some(wf),
                    Err(e) => {
                        drop(j);
                        self.fail_job(rec, format!("無法建立暫存資料夾: {}", e));
                        return false;
                    }
                }
            }
            j.work.as_ref().unwrap().path.clone()
        };

        // 下載 fMP4 init 檔
        let (init_known, segs_for_init) = {
            let j = rec.lock();
            (
                j.init_files.clone(),
                j.playlist.as_ref().map(|p| p.segments.clone()).unwrap_or_default(),
            )
        };
        match package::save_init_files(&self.client, &segs_for_init, &work_path, &init_known).await {
            Ok(updated) => rec.lock().init_files = updated,
            Err(e) => {
                self.fail_job(rec, e.to_string());
                return false;
            }
        }

        let (auto, cancel) = {
            let mut j = rec.lock();
            j.state = JobState::Running;
            j.message = j.notice.clone();
            (j.auto, j.cancel.clone())
        };

        let last_disk_check = Arc::new(Mutex::new(None::<Instant>));
        let mut retried = false;
        let mut outages = 0usize;
        let mut refreshes = 0usize;

        let final_reason: StopReason;
        let mut last_disk_msg;

        loop {
            let (live, playlist_snap) = {
                let j = rec.lock();
                (j.live, j.playlist.clone().unwrap_or_default())
            };
            let background = auto || live;
            let workers = if background { 4 } else { s.workers.max(1) };

            let feed = if live {
                let mgr_ref = self.clone();
                let rec_ref = rec.clone();
                let cancel_ref = cancel.clone();
                let refresh_fn: crate::engine::RefreshFn = Arc::new(move || {
                    let mgr = mgr_ref.clone();
                    let rec = rec_ref.clone();
                    let cancel = cancel_ref.clone();
                    Box::pin(async move { mgr.refresh_live_url(&rec, &cancel).await })
                });
                Some(LiveFeed::new(
                    self.client.clone(),
                    &playlist_snap,
                    Self::live_poll_interval(&playlist_snap, auto),
                    Some(refresh_fn),
                ))
            } else {
                None
            };

            let downloader = Downloader {
                client: self.client.clone(),
                folder: work_path.clone(),
                workers,
                attempts: 6,
                backoff_secs: 1.0,
                network_down_secs: 120,
                max_lost: 30,
                background,
                limiter: Some(self.limiter.clone()),
            };

            let rec_prog = rec.clone();
            let mgr_prog = self.clone();
            let work_prog = work_path.clone();
            let disk_chk = last_disk_check.clone();

            let outcome = downloader
                .run(playlist_snap.segments, feed, cancel.clone(), move |stats| {
                    rec_prog.lock().stats = stats;
                    let should_check = {
                        let mut last = disk_chk.lock();
                        if last.is_none_or(|at| at.elapsed() >= DISK_CHECK_INTERVAL) {
                            *last = Some(Instant::now());
                            true
                        } else {
                            false
                        }
                    };
                    if should_check {
                        let already_warned = rec_prog.lock().low_disk_warned;
                        if !already_warned {
                            if let Some(free) = files::free_bytes(&work_prog) {
                                if free < LOW_DISK_BYTES {
                                    let (id, label) = {
                                        let mut j = rec_prog.lock();
                                        j.low_disk_warned = true;
                                        (j.id, if j.name.is_empty() { j.source.clone() } else { j.name.clone() })
                                    };
                                    let gb = free as f64 / (1024.0 * 1024.0 * 1024.0);
                                    logs::warn("livekeeper.jobs", &format!("Low disk space for [{}]: {:.1} GB free", label, gb));
                                    mgr_prog.notify(
                                        "磁碟空間不足警告",
                                        format!("暫存磁碟剩餘空間不足 ({:.1} GB)，請盡快清理空間以免錄製中斷。", gb),
                                        Some(id),
                                        "error",
                                    );
                                }
                            }
                        }
                    }
                })
                .await;

            last_disk_msg = outcome.disk_message.clone();
            {
                let mut j = rec.lock();
                if let Some(ref mut pl) = j.playlist {
                    pl.segments = outcome.segments;
                    if !outcome.latest_playlist_url.is_empty() {
                        pl.url = outcome.latest_playlist_url;
                    }
                }
                if outcome.feed_ended {
                    j.live = false;
                }
            }

            let mut reason = outcome.reason;
            let still_live = rec.lock().live;
            if still_live && (outcome.feed_expired || reason == StopReason::Expired) {
                if refreshes < 5 {
                    refreshes += 1;
                    rec.lock().message = "播放授權已過期，正在重新取得直播網址…".to_string();
                    match self.refresh_live_url(rec, &cancel).await {
                        RefreshOutcome::NewUrl { url: new_url, .. } if !new_url.is_empty() => {
                            {
                                let mut j = rec.lock();
                                if let Some(ref mut pl) = j.playlist {
                                    pl.url = new_url;
                                    for seg in &mut pl.segments {
                                        if seg.state == SegmentState::Lost {
                                            seg.choice = 0;
                                            seg.downgraded = false;
                                            seg.state = SegmentState::Unknown;
                                        }
                                    }
                                }
                                j.message = j.notice.clone();
                            }
                            tokio::select! {
                                _ = cancel.cancelled() => {
                                    final_reason = StopReason::Aborted;
                                    break;
                                }
                                _ = tokio::time::sleep(Duration::from_secs(1)) => continue,
                            }
                        }
                        RefreshOutcome::Ended => {
                            rec.lock().live = false;
                            reason = StopReason::Completed;
                        }
                        _ => {
                            final_reason = StopReason::Expired;
                            break;
                        }
                    }
                } else {
                    final_reason = StopReason::Expired;
                    break;
                }
            }

            let (has_failed, has_problems) = {
                let j = rec.lock();
                let segs = j.playlist.as_ref().map(|p| p.segments.as_slice()).unwrap_or(&[]);
                let f = segs.iter().any(|s| s.state == SegmentState::Failed);
                let p = segs
                    .iter()
                    .any(|s| matches!(s.state, SegmentState::Failed | SegmentState::Lost));
                (f, p)
            };

            if reason == StopReason::Completed && !has_failed && (!has_problems || auto) {
                return true;
            }
            if !auto || matches!(reason, StopReason::Aborted | StopReason::Expired) {
                final_reason = reason;
                break;
            }
            if reason == StopReason::Network && outages < 120 {
                outages += 1;
            } else if retried {
                final_reason = reason;
                break;
            } else {
                retried = true;
            }
            rec.lock().message = format!("{}，稍後自動重試", reason.message());
            tokio::select! {
                _ = cancel.cancelled() => {
                    final_reason = StopReason::Aborted;
                    break;
                }
                _ = tokio::time::sleep(Duration::from_secs(60)) => {}
            }
            if let Some(ref mut pl) = rec.lock().playlist {
                for seg in &mut pl.segments {
                    if seg.state == SegmentState::Failed {
                        seg.state = SegmentState::Unknown;
                    }
                }
            }
        }

        let (any_done, still_live, id, name) = {
            let j = rec.lock();
            let done = j
                .playlist
                .as_ref()
                .map(|p| p.segments.iter().any(|s| s.state == SegmentState::Done))
                .unwrap_or(false);
            (done, j.live, j.id, j.name.clone())
        };
        if auto
            && (final_reason == StopReason::Completed || (final_reason == StopReason::Expired && !still_live))
            && any_done
        {
            return true;
        }
        let msg = if last_disk_msg.is_empty() {
            final_reason.message().to_string()
        } else {
            format!("{}: {}", final_reason.message(), last_disk_msg)
        };
        {
            let mut j = rec.lock();
            j.state = JobState::Paused;
            j.message = msg.clone();
        }
        if final_reason != StopReason::Aborted {
            self.notify("下載已暫停", format!("{}\n{}", name, msg), Some(id), "error");
        }
        false
    }

    async fn package_job(self: Arc<Self>, rec: Arc<Mutex<JobRecord>>) {
        let Some(ffmpeg) = self.ffmpeg.clone() else {
            self.fail_job(&rec, "找不到 ffmpeg.exe，無法封裝成 MP4".to_string());
            return;
        };

        rec.lock().state = JobState::Packaging;
        while self.game.playing() && !self.closing.is_cancelled() {
            rec.lock().message = "等待遊戲結束後再封裝".to_string();
            tokio::select! {
                _ = self.closing.cancelled() => break,
                _ = tokio::time::sleep(Duration::from_secs(3)) => {}
            }
        }

        let _permit = self.package_slot.acquire().await.unwrap();
        if self.closing.is_cancelled() {
            let mut j = rec.lock();
            j.state = JobState::Paused;
            j.message = "尚未封裝".to_string();
            return;
        }

        if let Err(e) = self.fetch_missing_init_files(&rec).await {
            self.fail_job(&rec, e.to_string());
            return;
        }

        let (work_path, segments, init_files, name, folder, auto, leftover, video_id, id) = {
            let mut j = rec.lock();
            j.message.clear();
            let Some(ref work) = j.work else {
                drop(j);
                self.fail_job(&rec, "找不到暫存資料夾".to_string());
                return;
            };
            (
                work.path.clone(),
                j.playlist.as_ref().map(|p| p.segments.clone()).unwrap_or_default(),
                j.init_files.clone(),
                j.name.clone(),
                j.folder.clone(),
                j.auto,
                j.leftover,
                j.video_id.clone(),
                j.id,
            )
        };

        let out_dir = self.output_dir(&folder);
        if let Err(e) = fs::create_dir_all(&out_dir) {
            self.fail_job(
                &rec,
                format!("無法使用儲存位置 {} ({})", out_dir.display(), e),
            );
            return;
        }
        let output = files::unique_path(&out_dir, &name);
        let output_clone = output.clone();
        let background = auto || self.game.playing();
        let closing = self.closing.clone();
        let rec_prog = rec.clone();

        let result = tokio::task::spawn_blocking(move || {
            package::package_blocking(
                &ffmpeg,
                &segments,
                &work_path,
                &output_clone,
                &init_files,
                background,
                &closing,
                move |pct| {
                    let mut j = rec_prog.lock();
                    j.stats.percent = pct;
                },
            )
        })
        .await;

        match result {
            Ok(Ok(())) => {
                let work = rec.lock().work.take();
                if let Some(mut work) = work {
                    let _ = tokio::task::spawn_blocking(move || work.remove()).await;
                }
                let summary_msg = {
                    let mut j = rec.lock();
                    j.output = output.to_string_lossy().to_string();
                    let msg = if leftover { "已合併".to_string() } else { j.summary() };
                    j.message = msg.clone();
                    j.state = JobState::Done;
                    // 釋放已完成任務的長 URL 記憶體
                    if let Some(ref mut pl) = j.playlist {
                        for seg in &mut pl.segments {
                            if seg.state == SegmentState::Done {
                                let k = seg.kind();
                                seg.candidates = vec![(k, String::new())];
                                seg.choice = 0;
                                seg.url.clear();
                                seg.init_url.clear();
                            }
                        }
                    }
                    msg
                };
                if !video_id.is_empty() {
                    self.settings.mark_handled(&video_id);
                }
                self.trim_done_auto_jobs();
                logs::info("livekeeper.jobs", &format!("Job completed [{}] -> {} ({})", name, output.display(), summary_msg));
                let file_label = output
                    .file_name()
                    .map(|f| f.to_string_lossy().to_string())
                    .unwrap_or(name);
                self.notify(
                    if auto { "錄製完成" } else { "影片下載完成" },
                    file_label,
                    Some(id),
                    "info",
                );
            }
            Ok(Err(e)) => self.fail_job(&rec, e.to_string()),
            Err(e) => self.fail_job(&rec, format!("封裝執行緒異常: {}", e)),
        }
    }

    /// 直播途中換了 init 檔時，封裝前補抓尚未下載的部分。
    async fn fetch_missing_init_files(&self, rec: &Arc<Mutex<JobRecord>>) -> Result<(), package::PackageError> {
        let (missing, known, folder) = {
            let j = rec.lock();
            let missing: Vec<Segment> = j
                .playlist
                .iter()
                .flat_map(|p| &p.segments)
                .filter(|s| !s.init_url.is_empty() && !j.init_files.contains_key(&s.init_url))
                .cloned()
                .collect();
            let Some(ref work) = j.work else {
                return Ok(());
            };
            (missing, j.init_files.clone(), work.path.clone())
        };
        if !missing.is_empty() {
            let updated = package::save_init_files(&self.client, &missing, &folder, &known).await?;
            rec.lock().init_files = updated;
        }
        Ok(())
    }

    fn trim_done_auto_jobs(&self) {
        let mut list = self.jobs.lock();
        let done_auto_ids: Vec<u64> = list
            .iter()
            .filter_map(|j| {
                let g = j.lock();
                (g.auto && g.state == JobState::Done).then_some(g.id)
            })
            .collect();
        if done_auto_ids.len() > MAX_DONE_AUTO_JOBS {
            let excess = done_auto_ids.len() - MAX_DONE_AUTO_JOBS;
            let drop_ids: HashSet<u64> = done_auto_ids.into_iter().take(excess).collect();
            list.retain(|j| !drop_ids.contains(&j.lock().id));
        }
    }
}
