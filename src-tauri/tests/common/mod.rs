//! 測試共用：模擬 Twitch (CDN、usher、GQL) 的本機伺服器與真實的小段影片。
#![allow(dead_code)] // 每個測試檔只用到其中一部分

use livekeeper_lib::jobs::{JobState, JobView, Manager, ManagerOptions, SettingsStore};
use livekeeper_lib::package::find_ffmpeg;
use livekeeper_lib::system::GameMonitor;
use parking_lot::Mutex;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

#[derive(Clone)]
pub struct Route {
    pub status: u16,
    pub body: Vec<u8>,
    pub reject_range: bool,
    /// 分成多塊、每塊之間等待的時間。
    pub chunk_delay: Duration,
    /// 前 N 次回 503。
    pub fail: usize,
    /// 第一次下載只送一半就斷線。
    pub truncate: bool,
    /// 要求壓縮時改給的內容 (Twitch 會依標頭給不同清單)。
    pub compressed_body: Option<Vec<u8>>,
}

impl Route {
    pub fn ok(body: impl Into<Vec<u8>>) -> Self {
        Self {
            status: 200,
            body: body.into(),
            reject_range: false,
            chunk_delay: Duration::ZERO,
            fail: 0,
            truncate: false,
            compressed_body: None,
        }
    }
    pub fn status(status: u16) -> Self {
        Self { status, ..Self::ok("") }
    }
}

#[derive(Clone, Default)]
pub struct Channel {
    pub login: &'static str,
    pub name: &'static str,
    pub online: bool,
    pub stream_id: &'static str,
    /// (影片編號, 是否錄製中, 開始時間)
    pub videos: Vec<(&'static str, bool, String)>,
}

/// GQL 回應的資料來源。
#[derive(Default)]
pub struct Twitch {
    pub channels: Vec<Channel>,
    pub missing: Vec<&'static str>,
    pub restricted: Vec<&'static str>,
    /// 前 N 次查詢回 503。
    pub outages: usize,
    pub queries: usize,
    pub invalid_token: bool,
    pub last_authorization: String,
}

impl Twitch {
    fn answer(&mut self, request: &Value) -> Value {
        let query = request["query"].as_str().unwrap_or("");
        let vars = &request["variables"];
        let token = |forbidden: bool| {
            json!({ "value": json!({"authorization": {"forbidden": forbidden}}).to_string(), "signature": "s" })
        };
        let find = |login: &Value| self.channels.iter().find(|c| Some(c.login) == login.as_str());
        let stream = |c: &Channel| match c.online {
            true => json!({ "id": c.stream_id, "title": format!("直播 {}", c.login), "createdAt": "2026-12-25T12:00:00Z" }),
            false => Value::Null,
        };
        let videos = |c: &Channel| {
            let edges: Vec<Value> = c
                .videos
                .iter()
                .map(|(id, recording, created)| {
                    let status = if *recording { "RECORDING" } else { "RECORDED" };
                    json!({ "node": { "id": id, "status": status, "createdAt": created, "lengthSeconds": 0 } })
                })
                .collect();
            json!({ "edges": edges })
        };
        let data = if query.contains("currentUser") {
            json!({ "currentUser": { "login": "me", "displayName": "Me" } })
        } else if query.contains("videoPlaybackAccessToken") {
            let id = vars["id"].as_str().unwrap_or("");
            if self.missing.contains(&id) {
                json!({ "video": null, "videoPlaybackAccessToken": null })
            } else {
                json!({
                    "video": { "id": id, "title": format!("標題 {id}"), "status": "RECORDED",
                               "createdAt": "2026-12-25T12:00:00Z", "owner": { "login": "chan", "displayName": "頻道" } },
                    "videoPlaybackAccessToken": token(self.restricted.contains(&id)),
                })
            }
        } else if query.contains("streamPlaybackAccessToken") {
            match find(&vars["l"]) {
                Some(c) => json!({
                    "user": { "login": c.login, "displayName": c.name, "stream": stream(c) },
                    "streamPlaybackAccessToken": token(false),
                }),
                None => json!({ "user": null }),
            }
        } else if query.contains("users(logins") {
            let users: Vec<Value> = self
                .channels
                .iter()
                .map(|c| json!({ "login": c.login, "displayName": c.name, "stream": stream(c), "videos": videos(c) }))
                .collect();
            json!({ "users": users })
        } else if query.contains("videos(first:1,") {
            match find(&vars["l"]) {
                Some(c) => json!({ "user": { "stream": stream(c), "videos": videos(c) } }),
                None => json!({ "user": null }),
            }
        } else {
            Value::Null
        };
        json!({ "data": data })
    }
}

type Hit = (String, bool); // (路徑, 是否帶 Range)

#[derive(Clone)]
pub struct MockServer {
    pub base: String,
    pub twitch: Arc<Mutex<Twitch>>,
    routes: Arc<Mutex<HashMap<String, Route>>>,
    hits: Arc<Mutex<Vec<Hit>>>,
}

impl MockServer {
    pub fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let server = Self {
            base: format!("http://{}", listener.local_addr().unwrap()),
            twitch: Arc::default(),
            routes: Arc::default(),
            hits: Arc::default(),
        };
        let handler = server.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                let handler = handler.clone();
                std::thread::spawn(move || handler.serve(stream));
            }
        });
        server
    }

    fn serve(&self, mut stream: TcpStream) {
        let mut reader = BufReader::new(stream.try_clone().unwrap());
        let mut request = String::new();
        let _ = reader.read_line(&mut request);
        let mut headers = HashMap::new();
        let mut line = String::new();
        while reader.read_line(&mut line).unwrap_or(0) > 2 {
            if let Some((name, value)) = line.split_once(':') {
                headers.insert(name.to_lowercase(), value.trim().to_string());
            }
            line.clear();
        }
        let mut parts = request.split(' ');
        let method = parts.next().unwrap_or("");
        let path = parts.next().unwrap_or("").to_string();

        if method == "POST" {
            let length = headers.get("content-length").and_then(|v| v.parse().ok()).unwrap_or(0);
            let mut body = vec![0; length];
            let _ = reader.read_exact(&mut body);
            let (status, answer) = {
                let mut twitch = self.twitch.lock();
                twitch.queries += 1;
                twitch.last_authorization = headers.get("authorization").cloned().unwrap_or_default();
                if twitch.outages > 0 {
                    twitch.outages -= 1;
                    (503, Vec::new())
                } else if twitch.invalid_token && !twitch.last_authorization.is_empty() {
                    (401, Vec::new())
                } else {
                    (200, twitch.answer(&serde_json::from_slice(&body).unwrap_or_default()).to_string().into_bytes())
                }
            };
            respond(&mut stream, status, &answer, "");
            return;
        }

        let ranged = headers.contains_key("range");
        self.hits.lock().push((path.clone(), ranged));
        let route = {
            let mut routes = self.routes.lock();
            // 沒有指定 query 的路由，接受任何 query (usher 網址帶有亂數)
            let bare = path.split('?').next().unwrap_or("").to_string();
            let key = if routes.contains_key(&path) { path } else { bare };
            match routes.get_mut(&key) {
                None => Route::status(404),
                Some(route) if route.fail > 0 => {
                    route.fail -= 1;
                    Route::status(503)
                }
                Some(route) => {
                    let current = route.clone();
                    if !ranged {
                        route.truncate = false;
                    }
                    current
                }
            }
        };
        if ranged && route.reject_range {
            respond(&mut stream, 405, b"", "");
        } else if ranged && route.status == 200 {
            let range = format!("Content-Range: bytes 0-0/{}\r\n", route.body.len());
            respond(&mut stream, 206, &route.body[..1], &range);
        } else {
            let compressed = headers.get("accept-encoding").is_some_and(|v| v.contains("gzip"));
            let body = match route.compressed_body {
                Some(body) if compressed => body,
                _ => route.body,
            };
            let _ = write!(
                stream,
                "HTTP/1.1 {} X\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                route.status,
                body.len()
            );
            let sent = if route.truncate { &body[..body.len() / 2] } else { &body[..] };
            for chunk in sent.chunks(body.len().div_ceil(8).max(1)) {
                if stream.write_all(chunk).is_err() {
                    return;
                }
                std::thread::sleep(route.chunk_delay);
            }
        }
    }

    pub fn set(&self, path: &str, route: Route) {
        self.routes.lock().insert(path.to_string(), route);
    }
    pub fn edit(&self, path: &str, change: impl FnOnce(&mut Route)) {
        change(self.routes.lock().get_mut(path).unwrap());
    }
    pub fn url(&self, path: &str) -> String {
        format!("{}{path}", self.base)
    }
    pub fn downloads(&self, path: &str) -> usize {
        self.hits.lock().iter().filter(|(p, ranged)| p == path && !ranged).count()
    }

    /// 發布一支 VOD，內容為前 `count` 片測試影片。
    pub fn publish_vod(&self, id: &str, count: usize) {
        self.publish(&format!("/vod/{id}.m3u8"), id, count, true);
    }
    /// 發布即時串流；`ended` 為 false 時表示仍在直播。
    pub fn publish_stream(&self, login: &str, count: usize, ended: bool) {
        self.publish(&format!("/api/channel/hls/{login}.m3u8"), login, count, ended);
    }
    fn publish(&self, list: &str, folder: &str, count: usize, ended: bool) {
        let names: Vec<String> = (0..count).map(|n| format!("/{folder}/{n}.ts")).collect();
        for (n, name) in names.iter().enumerate() {
            self.set(name, Route::ok(media().sound[n].clone()));
        }
        let names: Vec<&str> = names.iter().map(String::as_str).collect();
        self.set(list, Route::ok(m3u8(&names, ended)));
    }
}

fn respond(stream: &mut TcpStream, status: u16, body: &[u8], extra: &str) {
    let _ = write!(
        stream,
        "HTTP/1.1 {status} X\r\nContent-Length: {}\r\n{extra}Connection: close\r\n\r\n",
        body.len()
    );
    let _ = stream.write_all(body);
}

pub fn m3u8(names: &[&str], ended: bool) -> String {
    let mut text = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n".to_string();
    for name in names {
        text += &format!("#EXTINF:2.000,\n{name}\n");
    }
    if ended {
        text += "#EXT-X-ENDLIST\n";
    }
    text
}

pub struct TempDir(pub PathBuf);

impl TempDir {
    pub fn new() -> Self {
        // 路徑刻意包含空白、中文與 ffmpeg 清單會誤判的符號
        let dir = std::env::temp_dir().join(format!("lk 測試 & (100%) ' {}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

pub fn ffmpeg() -> PathBuf {
    find_ffmpeg(&[]).expect("測試需要 PATH 中有 ffmpeg.exe")
}

pub struct Media {
    /// 每片 2 秒，有聲。
    pub sound: Vec<Vec<u8>>,
    /// 每片 2 秒，靜音 (模擬消音版)。
    pub silent: Vec<Vec<u8>>,
    /// fMP4 的 init 檔與分片。
    pub init: Vec<u8>,
    pub fragments: Vec<Vec<u8>>,
}

pub fn media() -> &'static Media {
    static MEDIA: OnceLock<Media> = OnceLock::new();
    MEDIA.get_or_init(|| {
        let dir = TempDir::new();
        let run = |audio: &str, seconds: &str, output: &[&str]| {
            let status = Command::new(ffmpeg())
                .current_dir(&dir.0)
                .args(["-y", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30"])
                .args(["-f", "lavfi", "-i", audio, "-t", seconds, "-c:v", "libx264", "-preset", "ultrafast"])
                .args(["-g", "60", "-c:a", "aac"])
                .args(output)
                .status()
                .unwrap();
            assert!(status.success());
        };
        let ts = ["-f", "segment", "-segment_time", "2", "-segment_format", "mpegts"];
        let tone = "sine=frequency=440:sample_rate=48000";
        run(tone, "12", &[&ts[..], &["v%d.ts"]].concat());
        run("anullsrc=r=48000:cl=mono", "12", &[&ts[..], &["m%d.ts"]].concat());
        run(
            tone,
            "6",
            &[
                "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
                "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", "f%d.mp4", "f.m3u8",
            ],
        );
        let read = |name: String| std::fs::read(dir.0.join(name)).unwrap();
        Media {
            sound: (0..6).map(|n| read(format!("v{n}.ts"))).collect(),
            silent: (0..6).map(|n| read(format!("m{n}.ts"))).collect(),
            init: read("init.mp4".into()),
            fragments: (0..3).map(|n| read(format!("f{n}.mp4"))).collect(),
        }
    })
}

fn inspect(args: &[&str], path: &Path, after: &[&str]) -> String {
    let output = Command::new(ffmpeg()).arg("-nostdin").args(args).arg("-i").arg(path).args(after).output().unwrap();
    String::from_utf8_lossy(&output.stderr).into_owned()
}

/// 影片長度 (秒)。
pub fn duration(path: impl AsRef<Path>) -> f64 {
    let text = inspect(&[], path.as_ref(), &[]);
    let value = text.split("Duration: ").nth(1).and_then(|t| t.split(',').next()).unwrap_or("0:0:0");
    value.split(':').fold(0.0, |total, part| total * 60.0 + part.parse::<f64>().unwrap_or(0.0))
}

/// 指定時間點 1 秒內的平均音量 (dB)。靜音約為 -91。
pub fn volume(path: impl AsRef<Path>, at: &str) -> f64 {
    let after = ["-vn", "-af", "volumedetect", "-f", "null", "NUL"];
    let text = inspect(&["-ss", at, "-t", "1"], path.as_ref(), &after);
    let value = text.split("mean_volume: ").nth(1).and_then(|t| t.split(' ').next());
    value.and_then(|v| v.parse().ok()).expect("讀不到音量")
}

pub fn assert_seconds(path: impl AsRef<Path>, expected: f64) {
    let actual = duration(path);
    assert!((actual - expected).abs() < 0.4, "影片長度 {actual} 秒，預期 {expected} 秒");
}

/// 測試用的管理員：只使用 `dir` 內的資料夾，不連到真正的 Twitch。
pub fn manager_with(dir: &Path, server: Option<&MockServer>, game: GameMonitor) -> Arc<Manager> {
    let settings = Arc::new(SettingsStore::load(dir.join("settings.json")));
    settings
        .update(|s| {
            s.save_dir = dir.join("out").to_string_lossy().to_string();
            s.limit_mode = "off".into();
            s.watching = false;
        })
        .unwrap();
    let base = server.map_or("http://127.0.0.1:9".to_string(), |s| s.base.clone());
    Manager::with_options(
        settings,
        Some(ffmpeg()),
        ManagerOptions {
            endpoints: Some((format!("{base}/gql"), base)),
            game,
            temp_root: Some(dir.join("temp")),
            resume_retry_delays: vec![Duration::from_millis(20); 3],
            ..Default::default()
        },
    )
}

pub fn idle_game() -> GameMonitor {
    GameMonitor::with_detector(Arc::new(|| false), Duration::ZERO)
}

pub fn manager(dir: &Path) -> Arc<Manager> {
    manager_with(dir, None, idle_game())
}

pub fn wait_until(what: &str, mut condition: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while !condition() {
        assert!(Instant::now() < deadline, "等不到：{what}");
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// 等第一個任務進入指定狀態。
pub fn wait_job(mgr: &Arc<Manager>, state: JobState) -> JobView {
    wait_job_for(mgr, state, Duration::from_secs(20))
}

pub fn wait_job_for(mgr: &Arc<Manager>, state: JobState, limit: Duration) -> JobView {
    let deadline = Instant::now() + limit;
    loop {
        match mgr.snapshot().jobs.first().cloned() {
            Some(job) if job.state == state => return job,
            other => assert!(Instant::now() < deadline, "等不到 {state:?}，目前為 {other:?}"),
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

pub fn wait_job_id(mgr: &Arc<Manager>, id: u64, state: JobState) -> JobView {
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        match mgr.snapshot().jobs.iter().find(|j| j.id == id).cloned() {
            Some(job) if job.state == state => return job,
            other => assert!(Instant::now() < deadline, "任務 {id} 等不到 {state:?}，目前為 {other:?}"),
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}
