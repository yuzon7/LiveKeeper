//! 併發分片下載引擎 (.part 原子改名、256KB 緩衝寫入) 與直播持續輪詢 (LiveFeed)。

use crate::net::{is_gone, HttpClient, NetError};
use crate::playlist::{self as pl, CandidateKind, Playlist, Segment, SegmentState};
use crate::system::RateLimiter;
use parking_lot::Mutex;
use serde::Serialize;
use std::collections::{HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::fs::{self, File};
use tokio::io::{AsyncWriteExt, BufWriter};
use tokio::sync::Notify;
use tokio_util::sync::CancellationToken;
use url::Url;

#[derive(Debug, Clone, Default, Serialize)]
pub struct Stats {
    pub bytes: u64,
    pub percent: f64,
    pub speed: f64,
    pub eta: f64,
    pub done: usize,
    pub total: usize,
    pub seconds: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StopReason {
    Completed,
    Aborted,
    Disk,
    Network,
    Expired,
}

impl StopReason {
    pub fn message(self) -> &'static str {
        match self {
            StopReason::Aborted => "已停止",
            StopReason::Disk => "磁碟寫入失敗",
            StopReason::Network => "網路長時間沒有回應",
            StopReason::Expired => "連續多個片段遭拒 (403/404)，網址可能已過期",
            StopReason::Completed => "部分片段下載失敗",
        }
    }
}

struct SpeedMeter {
    samples: VecDeque<(Instant, u64)>,
    smooth: f64,
}

impl SpeedMeter {
    fn new() -> Self {
        Self {
            samples: VecDeque::new(),
            smooth: 0.0,
        }
    }

    fn update(&mut self, now: Instant, total: u64) -> f64 {
        self.samples.push_back((now, total));
        while self.samples.len() > 2
            && now.duration_since(self.samples[0].0) > Duration::from_secs(15)
        {
            self.samples.pop_front();
        }
        let (then, before) = self.samples[0];
        let dt = now.duration_since(then).as_secs_f64();
        let speed = if dt > 0.0 && total >= before {
            (total - before) as f64 / dt
        } else {
            0.0
        };
        if self.smooth <= 0.0 {
            self.smooth = speed;
        } else {
            self.smooth = 0.9 * self.smooth + 0.1 * speed;
        }
        speed
    }
}

pub enum RefreshOutcome {
    NewUrl { url: String, inherited_query: String },
    Ended,
    Unknown,
}

pub type RefreshFn = Arc<
    dyn Fn() -> std::pin::Pin<Box<dyn std::future::Future<Output = RefreshOutcome> + Send>>
        + Send
        + Sync,
>;

pub struct LiveFeed {
    pub client: HttpClient,
    pub playlist_url: String,
    pub inherited_query: String,
    pub interval: Duration,
    pub idle_limit: Duration,
    pub refresh: Option<RefreshFn>,
    pub ended: bool,
    pub expired: bool,
}

impl LiveFeed {
    pub fn new(
        client: HttpClient,
        playlist: &Playlist,
        interval_secs: f64,
        refresh: Option<RefreshFn>,
    ) -> Self {
        Self {
            client,
            playlist_url: playlist.url.clone(),
            inherited_query: playlist.inherited_query.clone(),
            interval: Duration::from_secs_f64(interval_secs),
            idle_limit: Duration::from_secs(600),
            refresh,
            ended: playlist.ended,
            expired: false,
        }
    }
}

struct SharedEngine {
    segments: Vec<Segment>,
    queue: VecDeque<usize>,
    active: usize,
    bytes: u64,
    lost_streak: usize,
    open: bool,
    reason: Option<StopReason>,
    disk_message: String,
    feed_ended: bool,
    feed_expired: bool,
    latest_playlist_url: String,
}

pub struct DownloadOutcome {
    pub reason: StopReason,
    pub segments: Vec<Segment>,
    pub disk_message: String,
    pub feed_ended: bool,
    pub feed_expired: bool,
    pub latest_playlist_url: String,
}

pub struct Downloader {
    pub client: HttpClient,
    pub folder: PathBuf,
    pub workers: usize,
    pub attempts: usize,
    pub backoff_secs: f64,
    pub network_down_secs: u64,
    pub max_lost: usize,
    pub background: bool,
    pub limiter: Option<Arc<RateLimiter>>,
}

impl Downloader {
    pub async fn run<F>(
        &self,
        segments: Vec<Segment>,
        feed: Option<LiveFeed>,
        cancel: CancellationToken,
        on_progress: F,
    ) -> DownloadOutcome
    where
        F: Fn(Stats) + Send + Sync + 'static,
    {
        let initial_bytes: u64 = segments
            .iter()
            .filter(|s| s.state == SegmentState::Done)
            .map(|s| s.size)
            .sum();
        let initial_queue: VecDeque<usize> = segments
            .iter()
            .enumerate()
            .filter(|(_, s)| !matches!(s.state, SegmentState::Done | SegmentState::Missing))
            .map(|(i, _)| i)
            .collect();

        let has_feed = feed.is_some();
        let latest_url = feed
            .as_ref()
            .map(|f| f.playlist_url.clone())
            .unwrap_or_default();

        let shared = Arc::new(Mutex::new(SharedEngine {
            segments,
            queue: initial_queue,
            active: 0,
            bytes: initial_bytes,
            lost_streak: 0,
            open: has_feed,
            reason: None,
            disk_message: String::new(),
            feed_ended: !has_feed,
            feed_expired: false,
            latest_playlist_url: latest_url,
        }));

        let notify = Arc::new(Notify::new());
        let internal_cancel = cancel.child_token();

        let mut handles = Vec::new();
        for _ in 0..self.workers.max(1) {
            let shared = shared.clone();
            let notify = notify.clone();
            let token = internal_cancel.clone();
            let client = self.client.clone();
            let folder = self.folder.clone();
            let limiter = self.limiter.clone();
            let attempts = self.attempts;
            let backoff = self.backoff_secs;
            let max_lost = self.max_lost;

            handles.push(tokio::spawn(async move {
                worker_loop(
                    shared, notify, token, client, folder, limiter, attempts, backoff, max_lost,
                )
                .await;
            }));
        }

        if let Some(feed) = feed {
            let shared = shared.clone();
            let notify = notify.clone();
            let token = internal_cancel.clone();
            handles.push(tokio::spawn(async move {
                follow_loop(shared, notify, token, feed).await;
            }));
        }

        let mut meter = SpeedMeter::new();
        let mut last_bytes = u64::MAX;
        let mut last_change = Instant::now();
        let mut next_draw = Instant::now();
        let draw_interval = if self.background {
            Duration::from_secs(1)
        } else {
            Duration::from_millis(300)
        };
        let tick = if self.background {
            Duration::from_millis(250)
        } else {
            Duration::from_millis(50)
        };

        loop {
            let now = Instant::now();
            let (reason_now, idle, current_bytes) = {
                let mut guard = shared.lock();
                let idle = guard.queue.is_empty() && guard.active == 0;
                if guard.reason.is_none() && idle && !guard.open {
                    // 取消時工作會立刻放下片段，看起來也像「全部做完」，不能當成下載完成
                    guard.reason = Some(if cancel.is_cancelled() {
                        StopReason::Aborted
                    } else {
                        StopReason::Completed
                    });
                }
                (guard.reason, idle, guard.bytes)
            };

            if reason_now.is_some() {
                break;
            }
            if cancel.is_cancelled() {
                shared.lock().reason = Some(StopReason::Aborted);
                break;
            }
            if current_bytes != last_bytes || idle {
                last_bytes = current_bytes;
                last_change = now;
            } else if now.duration_since(last_change) > Duration::from_secs(self.network_down_secs) {
                shared.lock().reason = Some(StopReason::Network);
                break;
            }

            if now >= next_draw {
                next_draw = now + draw_interval;
                let stats = compute_stats(&shared, &mut meter, now);
                on_progress(stats);
            }
            tokio::time::sleep(tick).await;
        }

        internal_cancel.cancel();
        notify.notify_waiters();

        let _ = tokio::time::timeout(Duration::from_secs(2), async {
            for h in handles {
                let _ = h.await;
            }
        })
        .await;

        let final_reason = shared.lock().reason.unwrap_or(StopReason::Aborted);
        if final_reason == StopReason::Completed {
            let stats = compute_stats(&shared, &mut meter, Instant::now());
            on_progress(stats);
        }

        // 逾時未結束的工作仍會以索引存取片段，因此複製而不是取走
        let guard = shared.lock();
        DownloadOutcome {
            reason: final_reason,
            segments: guard.segments.clone(),
            disk_message: guard.disk_message.clone(),
            feed_ended: guard.feed_ended,
            feed_expired: guard.feed_expired,
            latest_playlist_url: guard.latest_playlist_url.clone(),
        }
    }
}

fn compute_stats(shared: &Arc<Mutex<SharedEngine>>, meter: &mut SpeedMeter, now: Instant) -> Stats {
    let guard = shared.lock();
    let done_count = guard.segments.iter().filter(|s| s.state == SegmentState::Done).count();
    let count = guard
        .segments
        .iter()
        .filter(|s| s.state != SegmentState::Missing)
        .count();
    let sizes: Vec<u64> = guard
        .segments
        .iter()
        .filter_map(|s| (s.size > 0).then_some(s.size))
        .collect();
    let seconds: f64 = guard
        .segments
        .iter()
        .filter(|s| s.state == SegmentState::Done)
        .map(|s| s.duration)
        .sum();
    let current = guard.bytes;
    drop(guard);

    let total_est = if sizes.is_empty() {
        0.0
    } else {
        (sizes.iter().sum::<u64>() as f64 / sizes.len() as f64) * count as f64
    };
    let speed = meter.update(now, current);
    let percent = if done_count == count && count > 0 {
        100.0
    } else if total_est > 0.0 {
        (100.0 * current as f64 / total_est).min(99.9)
    } else {
        0.0
    };
    let eta = if meter.smooth > 1024.0 && total_est > current as f64 {
        (total_est - current as f64) / meter.smooth
    } else {
        -1.0
    };
    Stats {
        bytes: current,
        percent,
        speed,
        eta,
        done: done_count,
        total: count,
        seconds,
    }
}

#[allow(clippy::too_many_arguments)]
async fn worker_loop(
    shared: Arc<Mutex<SharedEngine>>,
    notify: Arc<Notify>,
    cancel: CancellationToken,
    client: HttpClient,
    folder: PathBuf,
    limiter: Option<Arc<RateLimiter>>,
    attempts: usize,
    backoff: f64,
    max_lost: usize,
) {
    loop {
        // 必須在檢查佇列之前建立，否則兩者之間送出的喚醒會遺失
        let wake = notify.notified();
        let seg_idx = {
            let mut guard = shared.lock();
            if cancel.is_cancelled() || guard.reason.is_some() {
                return;
            }
            if let Some(idx) = guard.queue.pop_front() {
                guard.active += 1;
                Some(idx)
            } else {
                None
            }
        };

        let Some(idx) = seg_idx else {
            tokio::select! {
                _ = cancel.cancelled() => return,
                _ = wake => continue,
            }
        };

        let disk_err = fetch_one_segment(
            &shared, &client, &folder, &limiter, &cancel, idx, attempts, backoff, max_lost,
        )
        .await;

        let mut guard = shared.lock();
        guard.active = guard.active.saturating_sub(1);
        if let Some(err_msg) = disk_err {
            guard.disk_message = err_msg;
            if guard.reason.is_none() {
                guard.reason = Some(StopReason::Disk);
            }
            notify.notify_waiters();
            return;
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn fetch_one_segment(
    shared: &Arc<Mutex<SharedEngine>>,
    client: &HttpClient,
    folder: &Path,
    limiter: &Option<Arc<RateLimiter>>,
    cancel: &CancellationToken,
    idx: usize,
    attempts: usize,
    backoff: f64,
    max_lost: usize,
) -> Option<String> {
    let (seg_index, candidates, mut choice) = {
        let guard = shared.lock();
        let seg = &guard.segments[idx];
        (seg.index, seg.candidates.clone(), seg.choice)
    };

    let ext = candidates
        .first()
        .and_then(|(_, u)| Url::parse(u).ok())
        .and_then(|u| {
            Path::new(u.path())
                .extension()
                .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
        })
        .filter(|e| matches!(e.as_str(), ".ts" | ".mp4" | ".m4s"))
        .unwrap_or_else(|| ".ts".to_string());

    let name = format!("seg_{:06}{}", seg_index, ext);
    let final_path = folder.join(&name);

    let mut attempt = 0usize;
    while !cancel.is_cancelled() {
        let url = &candidates[choice].1;
        match try_download_once(shared, client, url, &final_path, limiter, cancel).await {
            Ok((200, size)) => {
                let mut guard = shared.lock();
                let seg = &mut guard.segments[idx];
                seg.size = size;
                seg.file = name;
                seg.state = SegmentState::Done;
                seg.choice = choice;
                guard.lost_streak = 0;
                return None;
            }
            Ok((status, _)) if is_gone(status) => {
                if choice + 1 < candidates.len() {
                    choice += 1;
                    let mut guard = shared.lock();
                    let seg = &mut guard.segments[idx];
                    seg.choice = choice;
                    seg.downgraded = seg.kind() == CandidateKind::Muted;
                    attempt = 0;
                    continue;
                }
                let mut guard = shared.lock();
                guard.segments[idx].state = SegmentState::Lost;
                guard.lost_streak += 1;
                if guard.lost_streak >= max_lost && guard.reason.is_none() {
                    guard.reason = Some(StopReason::Expired);
                }
                return None;
            }
            Ok(_) => {
                attempt += 1;
                if attempt >= attempts {
                    shared.lock().segments[idx].state = SegmentState::Failed;
                    return None;
                }
                let wait = Duration::from_secs_f64((backoff * (1u64 << (attempt - 1)) as f64).min(30.0));
                tokio::select! {
                    _ = cancel.cancelled() => return None,
                    _ = tokio::time::sleep(wait) => {}
                }
            }
            Err(disk_msg) => return Some(disk_msg),
        }
    }
    None
}

async fn try_download_once(
    shared: &Arc<Mutex<SharedEngine>>,
    client: &HttpClient,
    url: &str,
    final_path: &Path,
    limiter: &Option<Arc<RateLimiter>>,
    cancel: &CancellationToken,
) -> Result<(u16, u64), String> {
    let part_path = PathBuf::from(format!("{}.part", final_path.display()));
    let file = File::create(&part_path)
        .await
        .map_err(|e| format_disk_error(&e))?;
    let writer = Arc::new(tokio::sync::Mutex::new(BufWriter::with_capacity(256 * 1024, file)));
    let received = Arc::new(std::sync::atomic::AtomicU64::new(0));
    let disk_error = Arc::new(Mutex::new(None::<String>));

    let res = client
        .download_stream(url, cancel, |chunk| {
            let writer = writer.clone();
            let shared = shared.clone();
            let limiter = limiter.clone();
            let received = received.clone();
            let disk_error = disk_error.clone();
            let cancel = cancel.clone();
            let data = chunk.to_vec();
            async move {
                let mut w = writer.lock().await;
                if let Err(e) = w.write_all(&data).await {
                    *disk_error.lock() = Some(format_disk_error(&e));
                    return Err(NetError::Aborted);
                }
                let len = data.len() as u64;
                received.fetch_add(len, std::sync::atomic::Ordering::Relaxed);
                shared.lock().bytes += len;
                drop(w);
                if let Some(lim) = limiter {
                    lim.wait_async(len, &cancel).await;
                }
                Ok(())
            }
        })
        .await;

    let total_received = received.load(std::sync::atomic::Ordering::Relaxed);

    let taken_disk_error = disk_error.lock().take();
    if let Some(err_msg) = taken_disk_error {
        {
            let mut guard = shared.lock();
            guard.bytes = guard.bytes.saturating_sub(total_received);
        }
        drop(writer);
        let _ = fs::remove_file(&part_path).await;
        return Err(err_msg);
    }

    match res {
        Ok(200) => {
            let flush_err = {
                let mut w = writer.lock().await;
                w.flush().await.err()
            };
            if let Some(e) = flush_err {
                {
                    let mut guard = shared.lock();
                    guard.bytes = guard.bytes.saturating_sub(total_received);
                }
                drop(writer);
                let _ = fs::remove_file(&part_path).await;
                return Err(format_disk_error(&e));
            }
            drop(writer);
            if let Err(e) = fs::rename(&part_path, final_path).await {
                {
                    let mut guard = shared.lock();
                    guard.bytes = guard.bytes.saturating_sub(total_received);
                }
                let _ = fs::remove_file(&part_path).await;
                return Err(format_disk_error(&e));
            }
            Ok((200, total_received))
        }
        Ok(status) => {
            {
                let mut guard = shared.lock();
                guard.bytes = guard.bytes.saturating_sub(total_received);
            }
            drop(writer);
            let _ = fs::remove_file(&part_path).await;
            Ok((status, 0))
        }
        Err(_) => {
            {
                let mut guard = shared.lock();
                guard.bytes = guard.bytes.saturating_sub(total_received);
            }
            drop(writer);
            let _ = fs::remove_file(&part_path).await;
            Ok((0, 0))
        }
    }
}

fn format_disk_error(err: &std::io::Error) -> String {
    if matches!(err.raw_os_error(), Some(39 | 112)) {
        "暫存磁碟空間不足".to_string()
    } else {
        format!("無法寫入暫存檔: {}", err)
    }
}

async fn follow_loop(
    shared: Arc<Mutex<SharedEngine>>,
    notify: Arc<Notify>,
    cancel: CancellationToken,
    mut feed: LiveFeed,
) {
    let mut known: HashSet<String> = {
        let guard = shared.lock();
        guard.segments.iter().map(|s| s.key()).collect()
    };
    let mut last_new = Instant::now();
    let mut gone = 0usize;
    let mut last_refresh: Option<Instant> = None;
    let refresh_cooldown = feed.interval.mul_f64(2.0).max(Duration::from_secs(15));

    while !feed.ended && !feed.expired && !cancel.is_cancelled() {
        let latest = match feed.client.get(&feed.playlist_url, &[], Some("gzip")).await {
            Ok((body, final_url)) => {
                let text = String::from_utf8_lossy(&body);
                match pl::parse(&text, &final_url) {
                    Ok(p) => {
                        gone = 0;
                        Some(p)
                    }
                    Err(_) => {
                        gone = 0;
                        None
                    }
                }
            }
            Err(NetError::HttpStatus { status, .. }) if is_gone(status) => {
                gone += 1;
                let now = Instant::now();
                let can_refresh = last_refresh
                    .map(|t| now.duration_since(t) >= refresh_cooldown)
                    .unwrap_or(true);
                if let Some(ref refresh_fn) = feed.refresh {
                    if gone >= 2 && can_refresh {
                        last_refresh = Some(now);
                        match refresh_fn().await {
                            RefreshOutcome::NewUrl { url, inherited_query } if !url.is_empty() => {
                                feed.playlist_url = url.clone();
                                feed.inherited_query = inherited_query;
                                shared.lock().latest_playlist_url = url;
                                gone = 0;
                                continue;
                            }
                            RefreshOutcome::Ended => {
                                feed.ended = true;
                                break;
                            }
                            _ => {}
                        }
                    }
                }
                if gone >= 20 {
                    if feed.refresh.is_some() {
                        feed.expired = true;
                        break;
                    }
                    feed.ended = true;
                }
                None
            }
            Err(_) => {
                gone = 0;
                None
            }
        };

        if let Some(mut latest_pl) = latest {
            if !feed.inherited_query.is_empty() {
                pl::apply_query(&mut latest_pl, &feed.inherited_query);
            }
            let mut fresh: Vec<Segment> = latest_pl
                .segments
                .into_iter()
                .filter(|s| !known.contains(&s.key()))
                .collect();
            if !fresh.is_empty() {
                last_new = Instant::now();
                let mut guard = shared.lock();
                let (mut next_index, mut clock) = guard
                    .segments
                    .last()
                    .map(|last| (last.index + 1, last.start + last.duration))
                    .unwrap_or((0, 0.0));
                for seg in &mut fresh {
                    seg.index = next_index;
                    seg.start = clock;
                    next_index += 1;
                    clock += seg.duration;
                    known.insert(seg.key());
                }
                let start_idx = guard.segments.len();
                guard.segments.extend(fresh);
                for i in start_idx..guard.segments.len() {
                    guard.queue.push_back(i);
                }
                notify.notify_waiters();
            }
            if latest_pl.ended || Instant::now().duration_since(last_new) > feed.idle_limit {
                feed.ended = true;
            }
        }

        if !feed.ended && !feed.expired {
            tokio::select! {
                _ = cancel.cancelled() => break,
                _ = tokio::time::sleep(feed.interval) => {}
            }
        }
    }

    let mut guard = shared.lock();
    guard.open = false;
    guard.feed_ended = feed.ended;
    guard.feed_expired = feed.expired;
    notify.notify_waiters();
}
