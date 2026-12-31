//! 播放清單解析、消音片段修復、下載重試與 MP4 封裝。

mod common;

use common::*;
use livekeeper_lib::engine::{Downloader, LiveFeed, StopReason};
use livekeeper_lib::net::HttpClient;
use livekeeper_lib::package::{package_blocking, save_init_files};
use livekeeper_lib::playlist::{self as pl, CandidateKind, Playlist, Segment, SegmentState};
use livekeeper_lib::system::RateLimiter;
use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio_util::sync::CancellationToken;

async fn probed(server: &MockServer, names: &[&str]) -> Playlist {
    server.set("/v/a.m3u8", Route::ok(m3u8(names, true)));
    let client = HttpClient::new(3);
    let mut playlist = pl::fetch(&client, &server.url("/v/a.m3u8"), 0).await.unwrap();
    assert!(pl::probe_all(&client, &mut playlist.segments, &CancellationToken::new(), 8, |_, _| {}, 0.01).await);
    playlist
}

fn downloader(folder: &Path) -> Downloader {
    Downloader {
        client: HttpClient::new(3),
        folder: folder.to_path_buf(),
        workers: 4,
        attempts: 4,
        backoff_secs: 0.01,
        network_down_secs: 10,
        max_lost: 5,
        background: false,
        limiter: None,
    }
}

fn package(segments: &[Segment], folder: &Path, output: &Path, init: &HashMap<String, String>) -> Result<(), String> {
    package_blocking(&ffmpeg(), segments, folder, output, init, false, &CancellationToken::new(), |_| {}).map_err(|e| e.to_string())
}

fn chosen(playlist: &Playlist) -> Vec<&str> {
    playlist.segments.iter().map(|s| s.candidates[s.choice].1.rsplit('/').next().unwrap()).collect()
}

#[tokio::test]
async fn original_audio_is_preferred_and_muted_is_last_resort() {
    let server = MockServer::start();
    for name in ["1.ts", "2.ts", "2-muted.ts", "3-muted.ts", "4-muted.ts"] {
        server.set(&format!("/v/{name}"), Route::ok("x".repeat(200)));
    }
    server.set("/v/3.ts", Route::status(403));
    let playlist = probed(&server, &["1.ts", "2-muted.ts", "3-muted.ts", "4.ts", "5.ts"]).await;
    assert_eq!(chosen(&playlist)[..4], ["1.ts", "2.ts", "3-muted.ts", "4-muted.ts"]);
    let report = pl::make_report(&playlist.segments);
    assert_eq!((report.marked, report.recovered, report.locked_count, report.missing_count), (2, 1, 2, 1));
    assert_eq!(report.locked_ranges, [(4.0, 8.0)]);
    assert_eq!(report.missing_ranges, [(8.0, 10.0)]);
}

#[tokio::test]
async fn server_errors_are_not_treated_as_muted() {
    let server = MockServer::start();
    server.set("/v/1.ts", Route { fail: 2, ..Route::ok("x") });
    server.set("/v/2.ts", Route { fail: 99, ..Route::ok("x") });
    server.set("/v/1-muted.ts", Route::ok("x"));
    server.set("/v/2-muted.ts", Route::ok("x"));
    let playlist = probed(&server, &["1-muted.ts", "2-muted.ts"]).await;
    let states: Vec<_> = playlist.segments.iter().map(|s| s.state).collect();
    assert_eq!(states, [SegmentState::Ready, SegmentState::Unknown]);
    assert_eq!(chosen(&playlist), ["1.ts", "2.ts"]);
}

#[tokio::test]
async fn picks_the_less_muted_list_and_the_best_quality() {
    let (server, client) = (MockServer::start(), HttpClient::new(3));
    let plain = Route::ok(m3u8(&["1-muted.ts", "2-muted.ts"], true));
    server.set("/v/a.m3u8", Route { compressed_body: Some(m3u8(&["1.ts", "2-muted.ts"], true).into()), ..plain });
    let playlist = pl::fetch(&client, &server.url("/v/a.m3u8"), 0).await.unwrap();
    assert_eq!(playlist.segments.iter().map(|s| s.mark.as_str()).collect::<Vec<_>>(), ["", "muted"]);

    server.set(
        "/m.m3u8",
        Route::ok(
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=9000000,RESOLUTION=1280x720\nlow/i.m3u8\n\
             #EXT-X-STREAM-INF:BANDWIDTH=6000000,CODECS=\"a,b\",RESOLUTION=1920x1080,FRAME-RATE=60.0\nhigh/i.m3u8\n",
        ),
    );
    server.set("/high/i.m3u8", Route::ok(m3u8(&["7.ts"], false)));
    let playlist = pl::fetch(&client, &server.url("/m.m3u8"), 0).await.unwrap();
    assert!(playlist.segments[0].url.ends_with("/high/7.ts"));
    assert!(!playlist.ended);

    server.set("/page", Route::ok("<html></html>"));
    let error = pl::fetch(&client, &server.url("/page"), 0).await.unwrap_err();
    assert!(error.to_string().contains("M3U8"), "{error}");
}

#[tokio::test]
async fn segment_urls_inherit_the_query_only_when_needed() {
    let (server, client, cancel) = (MockServer::start(), HttpClient::new(3), CancellationToken::new());
    let query = "?token=a%2Fb%26c&sig=x";
    server.set("/v/a.m3u8", Route::ok(m3u8(&["1.ts"], true)));
    server.set(&format!("/v/1.ts{query}"), Route::ok("x"));
    let url = server.url(&format!("/v/a.m3u8{query}"));
    let mut playlist = pl::fetch(&client, &url, 0).await.unwrap();
    assert!(pl::inherit_query_if_needed(&client, &mut playlist, &cancel).await);
    assert!(playlist.segments[0].candidates[0].1.ends_with(query));

    server.set("/v/1.ts", Route::ok("x"));
    let mut playlist = pl::fetch(&client, &url, 0).await.unwrap();
    assert!(!pl::inherit_query_if_needed(&client, &mut playlist, &cancel).await);
}

#[tokio::test]
async fn download_retries_falls_back_and_fetches_only_missing_parts() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    for name in ["1", "2", "2-muted", "3", "4"] {
        server.set(&format!("/v/{name}.ts"), Route::ok("x".repeat(200)));
    }
    let playlist = probed(&server, &["1.ts", "2.ts", "3.ts", "4.ts"]).await;
    // 分析通過之後，伺服器狀態才改變
    server.edit("/v/1.ts", |r| r.fail = 2);
    server.edit("/v/2.ts", |r| r.status = 403);
    server.edit("/v/3.ts", |r| r.truncate = true);
    server.edit("/v/4.ts", |r| r.fail = 99);
    let engine = downloader(&dir.0);
    let mut segments = engine.run(playlist.segments, None, CancellationToken::new(), |_| {}).await.segments;
    use SegmentState::{Done, Failed};
    assert_eq!(segments.iter().map(|s| s.state).collect::<Vec<_>>(), [Done, Done, Done, Failed]);
    assert!(segments[1].downgraded && segments[1].kind() == CandidateKind::Muted);
    assert_eq!(std::fs::metadata(dir.0.join(&segments[2].file)).unwrap().len(), 200, "斷線的片段要重抓完整");
    let parts = std::fs::read_dir(&dir.0).unwrap().flatten().filter(|e| e.path().extension().is_some_and(|x| x == "part"));
    assert_eq!(parts.count(), 0);

    server.edit("/v/4.ts", |r| r.fail = 0);
    segments[3].state = SegmentState::Unknown;
    let before = server.downloads("/v/1.ts");
    let outcome = engine.run(segments, None, CancellationToken::new(), |_| {}).await;
    assert_eq!((outcome.segments[3].state, server.downloads("/v/1.ts")), (Done, before));
}

#[tokio::test]
async fn expired_links_and_unwritable_folder_stop_the_download() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    let names: Vec<String> = (0..12).map(|n| format!("{n}.ts")).collect();
    for name in &names {
        server.set(&format!("/v/{name}"), Route::ok("x"));
    }
    let list: Vec<&str> = names.iter().map(String::as_str).collect();
    let playlist = probed(&server, &list).await;
    let missing = downloader(&dir.0.join("missing"));
    let outcome = missing.run(playlist.segments.clone(), None, CancellationToken::new(), |_| {}).await;
    assert_eq!(outcome.reason, StopReason::Disk);

    for name in &names {
        server.edit(&format!("/v/{name}"), |r| r.status = 403);
    }
    let outcome = downloader(&dir.0).run(playlist.segments, None, CancellationToken::new(), |_| {}).await;
    assert_eq!(outcome.reason, StopReason::Expired);
}

/// 關台後 Twitch 會把片段改名加上消音標記，不能因此重複下載；短暫故障也不能當成關台。
#[tokio::test]
async fn live_feed_survives_errors_and_renamed_segments() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    for n in 0..6 {
        server.set(&format!("/v/{n}.ts"), Route::ok(media().sound[n].clone()));
    }
    let client = HttpClient::new(3);
    server.set("/v/live.m3u8", Route::ok(m3u8(&["0.ts", "1.ts"], false)));
    let playlist = pl::fetch(&client, &server.url("/v/live.m3u8"), 0).await.unwrap();
    let feed = LiveFeed::new(client, &playlist, 0.05, None);
    let broadcast = {
        let server = server.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(300)).await;
            server.set("/v/live.m3u8", Route::status(503));
            tokio::time::sleep(Duration::from_millis(300)).await;
            let last = m3u8(&["0-unmuted.ts", "1-muted.ts", "2.ts", "3.ts", "4.ts", "5.ts"], true);
            server.set("/v/live.m3u8", Route::ok(last));
        })
    };
    let outcome = downloader(&dir.0).run(playlist.segments, Some(feed), CancellationToken::new(), |_| {}).await;
    broadcast.await.unwrap();
    assert_eq!(outcome.reason, StopReason::Completed);
    assert_eq!(outcome.segments.iter().map(|s| s.index).collect::<Vec<_>>(), [0, 1, 2, 3, 4, 5]);
    let output = dir.0.join("live.mp4");
    package(&outcome.segments, &dir.0, &output, &HashMap::new()).unwrap();
    assert_seconds(output, 12.0);
}

#[tokio::test]
async fn recovered_audio_is_kept_and_locked_part_stays_silent() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    for n in [0, 1, 2, 4, 5] {
        server.set(&format!("/v/{n}.ts"), Route::ok(media().sound[n].clone()));
    }
    for n in [2, 3] {
        server.set(&format!("/v/{n}-muted.ts"), Route::ok(media().silent[n].clone()));
    }
    let playlist = probed(&server, &["0.ts", "1.ts", "2-muted.ts", "3-muted.ts", "4.ts", "5.ts"]).await;
    let segments = downloader(&dir.0).run(playlist.segments, None, CancellationToken::new(), |_| {}).await.segments;
    let output = dir.0.join("精華 & 100% 'x' (1).mp4");
    package(&segments, &dir.0, &output, &HashMap::new()).unwrap();
    assert_seconds(&output, 12.0);
    assert!(volume(&output, "4.3") > -40.0, "找回的片段有聲音");
    assert!(volume(&output, "6.5") < -60.0, "鎖死的片段為靜音");
    assert!(volume(&output, "8.5") > -40.0, "後面的聲音沒有錯位");
}

#[tokio::test]
async fn failed_packaging_never_leaves_a_broken_video() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    server.set("/v/0.ts", Route::ok(media().sound[0].clone()));
    let playlist = probed(&server, &["0.ts"]).await;
    let mut segments = downloader(&dir.0).run(playlist.segments, None, CancellationToken::new(), |_| {}).await.segments;
    let output = dir.0.join("bad.mp4");

    let stopped = CancellationToken::new();
    stopped.cancel();
    let error = package_blocking(&ffmpeg(), &segments, &dir.0, &output, &HashMap::new(), false, &stopped, |_| {}).unwrap_err();
    assert!(error.to_string().contains("中斷"));
    assert!(!output.exists());

    segments[0].duration = 120.0; // 成品遠短於預期
    let error = package(&segments, &dir.0, &output, &HashMap::new()).unwrap_err();
    assert!(error.contains("長度異常"), "{error}");
    assert!(!output.exists());
    assert!(dir.0.join(&segments[0].file).exists(), "原始分片必須保留");
}

#[tokio::test]
async fn fragmented_mp4_streams_are_packaged() {
    let (dir, server, client) = (TempDir::new(), MockServer::start(), HttpClient::new(3));
    server.set("/v/init.mp4", Route::ok(media().init.clone()));
    for (n, body) in media().fragments.iter().enumerate() {
        server.set(&format!("/v/f{n}.mp4"), Route::ok(body.clone()));
    }
    let list = m3u8(&["f0.mp4", "f1.mp4", "f2.mp4"], true).replacen("#EXTINF", "#EXT-X-MAP:URI=\"init.mp4\"\n#EXTINF", 1);
    server.set("/v/f.m3u8", Route::ok(list));
    let playlist = pl::fetch(&client, &server.url("/v/f.m3u8"), 0).await.unwrap();
    let init = save_init_files(&client, &playlist.segments, &dir.0, &HashMap::new()).await.unwrap();
    let segments = downloader(&dir.0).run(playlist.segments, None, CancellationToken::new(), |_| {}).await.segments;
    let output = dir.0.join("f.mp4");
    package(&segments, &dir.0, &output, &init).unwrap();
    assert_seconds(output, 6.0);
}

#[tokio::test]
async fn speed_limit_is_respected() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    server.set("/v/1.ts", Route::ok(vec![1u8; 3_000_000]));
    let playlist = probed(&server, &["1.ts"]).await;
    let mut engine = downloader(&dir.0);
    engine.limiter = Some(Arc::new(RateLimiter::new(Arc::new(|| 2_000_000.0))));
    let started = Instant::now();
    let outcome = engine.run(playlist.segments, None, CancellationToken::new(), |_| {}).await;
    assert_eq!(outcome.reason, StopReason::Completed);
    assert!(started.elapsed() > Duration::from_millis(1100), "2 MB/s 時 3 MB 不可能這麼快：{:?}", started.elapsed());
}
