//! M3U8 解析、Twitch 廣告過濾、雙標頭比對、候選網址、併發有聲版本探測與修復報告。

use crate::net::{is_gone, HttpClient, NetError};
use futures_util::stream::{self, StreamExt};
use once_cell::sync::Lazy;
use regex::Regex;
use serde::Serialize;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;
use thiserror::Error;
use tokio_util::sync::CancellationToken;
use url::Url;

static SEGMENT_NAME_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"^(?P<stem>.*?)(?:-(?P<mark>unmuted|muted))?(?P<ext>\.(?:ts|mp4|m4s))$").unwrap());
static AD_TITLE_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"(?i)amazon|twitch-stitched-ad|stitched-ad").unwrap());
static EXTINF_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"^#EXTINF:\s*([\d.]+)(?:,(.*))?$").unwrap());
static TARGET_DUR_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"^#EXT-X-TARGETDURATION:\s*([\d.]+)").unwrap());
static MEDIA_SEQ_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"^#EXT-X-MEDIA-SEQUENCE:\s*(\d+)").unwrap());
static MAP_URI_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r#"URI="([^"]+)""#).unwrap());
static RES_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"RESOLUTION=(\d+)x(\d+)").unwrap());
static FPS_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"FRAME-RATE=([\d.]+)").unwrap());
static BW_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"[:,]BANDWIDTH=(\d+)").unwrap());

#[derive(Debug, Error)]
pub enum PlaylistError {
    #[error("{0}")]
    Invalid(String),
    #[error(transparent)]
    Net(#[from] NetError),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum CandidateKind {
    Plain,
    Unmuted,
    Muted,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SegmentState {
    New,
    Ready,
    Unknown,
    Missing,
    Done,
    Failed,
    Lost,
}

#[derive(Debug, Clone)]
pub struct Segment {
    pub index: usize,
    pub start: f64,
    pub duration: f64,
    pub url: String,
    pub mark: String,
    pub candidates: Vec<(CandidateKind, String)>,
    pub init_url: String,
    pub choice: usize,
    pub state: SegmentState,
    pub size: u64,
    pub file: String,
    pub downgraded: bool,
}

impl Segment {
    pub fn kind(&self) -> CandidateKind {
        self.candidates
            .get(self.choice)
            .map(|(k, _)| *k)
            .unwrap_or(CandidateKind::Plain)
    }

    pub fn key(&self) -> String {
        let u = self
            .candidates
            .first()
            .map(|(_, url)| url.as_str())
            .unwrap_or(self.url.as_str());
        Url::parse(u)
            .map(|p| p.path().to_string())
            .unwrap_or_else(|_| u.to_string())
    }
}

#[derive(Debug, Clone)]
pub struct Variant {
    pub pixels: u64,
    pub fps_milli: u64,
    pub bandwidth: u64,
    pub label: String,
    pub url: String,
}

#[derive(Debug, Clone, Default)]
pub struct Playlist {
    pub url: String,
    pub segments: Vec<Segment>,
    pub variants: Vec<Variant>,
    pub ended: bool,
    pub quality: String,
    pub inherited_query: String,
    pub target_duration: f64,
    pub media_sequence: u64,
    pub is_live_hls: bool,
}

impl Playlist {
    pub fn seconds(&self) -> f64 {
        self.segments.iter().map(|s| s.duration).sum()
    }
}

/// 依「無後綴 -> -unmuted -> -muted」產生候選，只改檔名、不動 query。
pub fn make_candidates(url: &str) -> Vec<(CandidateKind, String)> {
    let (path, tail) = match url.split_once('?') {
        Some((p, q)) => (p, format!("?{}", q)),
        None => (url, String::new()),
    };
    let Some(caps) = SEGMENT_NAME_RE.captures(path) else {
        return vec![(CandidateKind::Plain, url.to_string())];
    };
    let stem = &caps["stem"];
    let ext = &caps["ext"];
    vec![
        (CandidateKind::Plain, format!("{}{}{}", stem, ext, tail)),
        (CandidateKind::Unmuted, format!("{}-unmuted{}{}", stem, ext, tail)),
        (CandidateKind::Muted, format!("{}-muted{}{}", stem, ext, tail)),
    ]
}

fn parse_quality(info: &str) -> (u64, u64, u64, String) {
    let (pixels, size_label) = match RES_RE.captures(info) {
        Some(c) => {
            let w: u64 = c[1].parse().unwrap_or(0);
            let h: u64 = c[2].parse().unwrap_or(0);
            (w * h, format!("{}x{} ", w, h))
        }
        None => (0, String::new()),
    };
    let fps: f64 = FPS_RE
        .captures(info)
        .and_then(|c| c[1].parse().ok())
        .unwrap_or(0.0);
    let bw: u64 = BW_RE
        .captures(info)
        .and_then(|c| c[1].parse().ok())
        .unwrap_or(0);
    let fps_str = if (fps.fract()).abs() < 1e-6 {
        format!("{}", fps as u64)
    } else {
        format!("{:.1}", fps)
    };
    let label = format!("{}{}fps {:.1} Mbps", size_label, fps_str, bw as f64 / 1e6);
    (pixels, (fps * 1000.0) as u64, bw, label)
}

pub fn parse(text: &str, base_url: &str) -> Result<Playlist, PlaylistError> {
    let cleaned = text.trim_start_matches(|c: char| c == '\u{feff}' || c.is_whitespace());
    if !cleaned.starts_with("#EXTM3U") {
        return Err(PlaylistError::Invalid("這個網址的內容不是 M3U8 清單".to_string()));
    }
    let base = Url::parse(base_url)
        .map_err(|_| PlaylistError::Invalid("無效的 M3U8 網址".to_string()))?;

    let mut playlist = Playlist {
        url: base_url.to_string(),
        ..Default::default()
    };
    let mut duration = 0.0f64;
    let mut clock = 0.0f64;
    let mut init_url = String::new();
    let mut stream_info: Option<String> = None;
    let mut in_ad = false;
    let mut ad_seen_segment = false;
    let mut in_scte35 = false;
    let mut extinf_ad = false;

    for raw_line in cleaned.lines() {
        let line = raw_line.trim();
        if line.is_empty() {
            continue;
        }
        if line.starts_with("#EXTINF:") {
            if let Some(caps) = EXTINF_RE.captures(line) {
                duration = caps[1].parse().unwrap_or(0.0);
                let title = caps.get(2).map(|m| m.as_str().trim()).unwrap_or("");
                extinf_ad = !title.is_empty() && AD_TITLE_RE.is_match(title);
            } else {
                duration = 0.0;
                extinf_ad = false;
            }
        } else if line.starts_with("#EXT-X-STREAM-INF:") {
            stream_info = Some(line.to_string());
        } else if line.starts_with("#EXT-X-TARGETDURATION:") {
            if let Some(caps) = TARGET_DUR_RE.captures(line) {
                playlist.target_duration = caps[1].parse().unwrap_or(0.0);
            }
        } else if line.starts_with("#EXT-X-MEDIA-SEQUENCE:") {
            if let Some(caps) = MEDIA_SEQ_RE.captures(line) {
                playlist.media_sequence = caps[1].parse().unwrap_or(0);
            }
        } else if line.starts_with("#EXT-X-DATERANGE:") {
            let upper = line.to_uppercase();
            if upper.contains("SCTE35-IN") {
                in_ad = false;
                ad_seen_segment = false;
            } else if upper.contains("TWITCH-STITCHED-AD") || upper.contains("SCTE35-OUT") {
                in_ad = true;
                ad_seen_segment = false;
            } else {
                in_ad = false;
                ad_seen_segment = false;
            }
        } else if line.starts_with("#EXT-X-SCTE35-OUT") {
            in_scte35 = true;
        } else if line.starts_with("#EXT-X-SCTE35-IN") {
            in_scte35 = false;
        } else if line == "#EXT-X-DISCONTINUITY" {
            if in_ad && ad_seen_segment {
                in_ad = false;
                ad_seen_segment = false;
            }
        } else if line.starts_with("#EXT-X-ENDLIST") {
            playlist.ended = true;
        } else if line.starts_with("#EXT-X-MAP:") {
            init_url = MAP_URI_RE
                .captures(line)
                .and_then(|c| base.join(&c[1]).ok())
                .map(|u| u.to_string())
                .unwrap_or_default();
        } else if line.starts_with("#EXT-X-KEY:") && !line.contains("METHOD=NONE") {
            return Err(PlaylistError::Invalid("此清單為加密串流，本工具不支援".to_string()));
        } else if line.starts_with("#EXT-X-BYTERANGE") {
            return Err(PlaylistError::Invalid("此清單使用 BYTERANGE 分段格式，本工具不支援".to_string()));
        } else if line.starts_with('#') {
            continue;
        } else {
            let resolved = base
                .join(line)
                .map_err(|_| PlaylistError::Invalid("清單含有不支援的位址".to_string()))?;
            if !matches!(resolved.scheme(), "http" | "https") {
                return Err(PlaylistError::Invalid("清單含有不支援的位址".to_string()));
            }
            if let Some(info_line) = stream_info.take() {
                let (pixels, fps_milli, bandwidth, label) = parse_quality(&info_line);
                playlist.variants.push(Variant {
                    pixels,
                    fps_milli,
                    bandwidth,
                    label,
                    url: resolved.to_string(),
                });
                continue;
            }
            let path_lower = resolved.path().to_lowercase();
            let host_lower = resolved.host_str().unwrap_or("").to_lowercase();
            let url_is_ad = path_lower.contains("/stitched-ad")
                || path_lower.contains("amazon-adsystem")
                || host_lower.contains("amazon-adsystem");
            if in_ad || in_scte35 || extinf_ad || url_is_ad {
                if in_ad {
                    ad_seen_segment = true;
                }
                duration = 0.0;
                extinf_ad = false;
                continue;
            }
            let mark = SEGMENT_NAME_RE
                .captures(resolved.path())
                .and_then(|c| c.name("mark"))
                .map(|m| m.as_str().to_string())
                .unwrap_or_default();
            let full_url = resolved.to_string();
            let idx = playlist.segments.len();
            playlist.segments.push(Segment {
                index: idx,
                start: clock,
                duration,
                candidates: make_candidates(&full_url),
                url: full_url,
                mark,
                init_url: init_url.clone(),
                choice: 0,
                state: SegmentState::New,
                size: 0,
                file: String::new(),
                downgraded: false,
            });
            clock += duration;
            duration = 0.0;
            extinf_ad = false;
        }
    }
    Ok(playlist)
}

/// 以兩種 Accept-Encoding 各抓一次，採用消音標記較少的一份。
pub fn fetch<'a>(
    client: &'a HttpClient,
    url: &'a str,
    depth: usize,
) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<Playlist, PlaylistError>> + Send + 'a>> {
    Box::pin(async move {
        let mut found = Vec::new();
        let mut last_err: Option<PlaylistError> = None;

        for enc in ["deflate, gzip", ""] {
            match client.get(url, &[], Some(enc)).await {
                Ok((body, final_url)) => {
                    let text = String::from_utf8_lossy(&body);
                    match parse(&text, &final_url) {
                        Ok(pl) => found.push(pl),
                        Err(e) => last_err = Some(e),
                    }
                }
                Err(e) => last_err = Some(PlaylistError::Net(e)),
            }
        }
        if found.is_empty() {
            return Err(last_err.unwrap_or_else(|| PlaylistError::Invalid("無法取得清單".to_string())));
        }
        for pl in &found {
            if !pl.variants.is_empty() {
                if depth >= 2 {
                    return Err(PlaylistError::Invalid("Master 清單巢狀層數過多".to_string()));
                }
                let best_var = pl
                    .variants
                    .iter()
                    .max_by_key(|v| (v.pixels, v.fps_milli, v.bandwidth))
                    .unwrap();
                let mut child = fetch(client, &best_var.url, depth + 1).await?;
                child.quality = best_var.label.clone();
                return Ok(child);
            }
        }
        let best = found
            .into_iter()
            .min_by_key(|p| {
                let muted = p.segments.iter().filter(|s| s.mark == "muted").count();
                let marked = p.segments.iter().filter(|s| !s.mark.is_empty()).count();
                (std::cmp::Reverse(p.segments.len()), muted, marked)
            })
            .unwrap();
        if best.segments.is_empty() {
            return Err(PlaylistError::Invalid("清單內沒有任何影片片段".to_string()));
        }
        Ok(best)
    })
}

pub fn apply_query(playlist: &mut Playlist, query: &str) {
    let host = Url::parse(&playlist.url)
        .ok()
        .and_then(|u| u.host_str().map(|h| h.to_string()))
        .unwrap_or_default();

    let add = |raw: &str| -> String {
        if raw.is_empty() {
            return String::new();
        }
        if let Ok(u) = Url::parse(raw) {
            if u.host_str() == Some(host.as_str()) && u.query().is_none() {
                return format!("{}?{}", raw, query);
            }
        }
        raw.to_string()
    };

    for seg in &mut playlist.segments {
        for (_, u) in &mut seg.candidates {
            *u = add(u);
        }
        seg.init_url = add(&seg.init_url);
    }
    playlist.inherited_query = query.to_string();
}

async fn first_available(client: &HttpClient, urls: &[String], cancel: &CancellationToken) -> Option<bool> {
    for url in urls {
        match client.probe(url, cancel).await {
            Ok((200 | 206, _)) => return Some(true),
            Ok((status, _)) if is_gone(status) => continue,
            _ => return None,
        }
    }
    Some(false)
}

pub async fn inherit_query_if_needed(
    client: &HttpClient,
    playlist: &mut Playlist,
    cancel: &CancellationToken,
) -> bool {
    let query = match Url::parse(&playlist.url).ok().and_then(|u| u.query().map(|q| q.to_string())) {
        Some(q) if !q.is_empty() => q,
        _ => return false,
    };
    let sample_len = playlist.segments.len().min(3);
    for seg in &playlist.segments[..sample_len] {
        let plain_urls: Vec<String> = seg.candidates.iter().map(|(_, u)| u.clone()).collect();
        if first_available(client, &plain_urls, cancel).await != Some(false) {
            return false;
        }
    }
    let mut any_with_query = false;
    for seg in &playlist.segments[..sample_len] {
        let q_urls: Vec<String> = seg.candidates.iter().map(|(_, u)| format!("{}?{}", u, query)).collect();
        if first_available(client, &q_urls, cancel).await == Some(true) {
            any_with_query = true;
            break;
        }
    }
    if any_with_query {
        apply_query(playlist, &query);
        true
    } else {
        false
    }
}

pub async fn probe_segment(
    client: &HttpClient,
    seg: &mut Segment,
    cancel: &CancellationToken,
    attempts: usize,
    backoff_secs: f64,
) {
    for choice in 0..seg.candidates.len() {
        seg.choice = choice;
        let url = seg.candidates[choice].1.clone();
        let mut transient_exhausted = true;
        for attempt in 0..attempts {
            if cancel.is_cancelled() {
                return;
            }
            let (status, size) = match client.probe(&url, cancel).await {
                Ok(res) => res,
                Err(NetError::Aborted) => return,
                Err(_) => (0, 0),
            };
            if matches!(status, 200 | 206) {
                seg.state = SegmentState::Ready;
                seg.size = size;
                return;
            }
            if is_gone(status) {
                transient_exhausted = false;
                break;
            }
            if attempt + 1 < attempts {
                let delay = Duration::from_secs_f64(backoff_secs * (1u64 << attempt) as f64);
                tokio::select! {
                    _ = cancel.cancelled() => return,
                    _ = tokio::time::sleep(delay) => {}
                }
            }
        }
        if transient_exhausted {
            seg.state = SegmentState::Unknown;
            return;
        }
    }
    seg.state = SegmentState::Missing;
    seg.choice = 0;
}

/// 併發探測全部片段。回傳 false 代表被取消。
pub async fn probe_all<F>(
    client: &HttpClient,
    segments: &mut [Segment],
    cancel: &CancellationToken,
    workers: usize,
    on_progress: F,
    backoff_secs: f64,
) -> bool
where
    F: Fn(usize, usize) + Send + Sync + 'static,
{
    let total = segments.len();
    if total == 0 {
        return true;
    }
    let done = Arc::new(AtomicUsize::new(0));
    let on_progress = Arc::new(on_progress);

    // 暫時移出 segments 進行併發處理，完成後依原順序放回
    let mut owned: Vec<(usize, Segment)> = segments
        .iter()
        .cloned()
        .enumerate()
        .collect();

    let results: Vec<(usize, Segment)> = stream::iter(owned.drain(..))
        .map(|(idx, mut seg)| {
            let client = client.clone();
            let cancel = cancel.clone();
            let done = done.clone();
            let on_progress = on_progress.clone();
            async move {
                probe_segment(&client, &mut seg, &cancel, 3, backoff_secs).await;
                let n = done.fetch_add(1, Ordering::Relaxed) + 1;
                on_progress(n, total);
                (idx, seg)
            }
        })
        .buffer_unordered(workers.max(1))
        .collect()
        .await;

    if cancel.is_cancelled() {
        return false;
    }
    for (idx, seg) in results {
        segments[idx] = seg;
    }
    true
}

/// 把相鄰片段合併成 `[(開始秒, 結束秒)]`。
pub fn time_ranges(segments: &[&Segment]) -> Vec<(f64, f64)> {
    let mut sorted: Vec<&Segment> = segments.to_vec();
    sorted.sort_by_key(|s| s.index);
    let mut ranges: Vec<(f64, f64)> = Vec::new();
    let mut last: Option<usize> = None;
    for seg in sorted {
        if let Some(prev) = last {
            if seg.index == prev + 1 {
                if let Some(r) = ranges.last_mut() {
                    r.1 = seg.start + seg.duration;
                }
                last = Some(seg.index);
                continue;
            }
        }
        ranges.push((seg.start, seg.start + seg.duration));
        last = Some(seg.index);
    }
    ranges
}

#[derive(Debug, Clone, Serialize)]
pub struct ReportSummary {
    pub total: usize,
    pub marked: usize,
    pub recovered: usize,
    pub locked_count: usize,
    pub locked_ranges: Vec<(f64, f64)>,
    pub missing_count: usize,
    pub missing_ranges: Vec<(f64, f64)>,
    pub unknown: usize,
    pub bytes: u64,
    pub percent: f64,
}

pub fn make_report(segments: &[Segment]) -> ReportSummary {
    let ready: Vec<&Segment> = segments.iter().filter(|s| s.state == SegmentState::Ready).collect();
    let missing: Vec<&Segment> = segments.iter().filter(|s| s.state == SegmentState::Missing).collect();
    let missing_count = missing.len();
    let sizes: Vec<u64> = segments.iter().filter_map(|s| (s.size > 0).then_some(s.size)).collect();
    let avg = if sizes.is_empty() {
        0.0
    } else {
        sizes.iter().sum::<u64>() as f64 / sizes.len() as f64
    };
    let marked = segments.iter().filter(|s| !s.mark.is_empty()).count();
    let recovered = ready
        .iter()
        .filter(|s| !s.mark.is_empty() && s.kind() != CandidateKind::Muted)
        .count();
    let locked: Vec<&Segment> = ready
        .iter()
        .copied()
        .filter(|s| s.kind() == CandidateKind::Muted)
        .collect();
    let unknown = segments.iter().filter(|s| s.state == SegmentState::Unknown).count();
    let percent = if marked > 0 {
        100.0 * recovered as f64 / marked as f64
    } else {
        0.0
    };

    ReportSummary {
        total: segments.len(),
        marked,
        recovered,
        locked_count: locked.len(),
        locked_ranges: time_ranges(&locked),
        missing_count,
        missing_ranges: time_ranges(&missing),
        unknown,
        bytes: (avg * (segments.len().saturating_sub(missing_count)) as f64) as u64,
        percent,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn candidates_preserve_query() {
        let c = make_candidates("https://cdn/10-muted.ts?token=abc");
        assert_eq!(c[0], (CandidateKind::Plain, "https://cdn/10.ts?token=abc".into()));
        assert_eq!(c[1], (CandidateKind::Unmuted, "https://cdn/10-unmuted.ts?token=abc".into()));
        assert_eq!(c[2], (CandidateKind::Muted, "https://cdn/10-muted.ts?token=abc".into()));
    }

    #[test]
    fn filters_stitched_ads() {
        let m3u8 = "#EXTM3U\n\
#EXT-X-TARGETDURATION:2\n\
#EXTINF:2.0,live\n\
0.ts\n\
#EXT-X-DATERANGE:ID=\"stitched-ad-1\",CLASS=\"twitch-stitched-ad\"\n\
#EXTINF:2.0,Amazon\n\
ad_0.ts\n\
#EXT-X-DISCONTINUITY\n\
#EXTINF:2.0,live\n\
1.ts\n\
#EXT-X-ENDLIST\n";
        let pl = parse(m3u8, "https://cdn.example.com/hls/index.m3u8").unwrap();
        assert_eq!(pl.segments.len(), 2);
        assert!(pl.ended);
        assert!(pl.segments[0].url.ends_with("/0.ts"));
        assert!(pl.segments[1].url.ends_with("/1.ts"));
    }
}
