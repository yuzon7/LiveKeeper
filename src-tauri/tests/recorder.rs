//! 以本機模擬伺服器驗證下載、直播換授權、續傳、封裝與設定相容性。

mod common;

use common::*;
use livekeeper_lib::engine::{Downloader, LiveFeed, RefreshOutcome, StopReason};
use livekeeper_lib::files;
use livekeeper_lib::jobs::{JobState, SettingsStore};
use livekeeper_lib::net::HttpClient;
use livekeeper_lib::playlist::{self, SegmentState};
use parking_lot::Mutex;
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio_util::sync::CancellationToken;

fn serve_vod(server: &MockServer) {
    for (i, body) in media().sound[..3].iter().enumerate() {
        server.set(&format!("/{i}.ts"), Route::ok(body.clone()));
    }
    server.set("/index.m3u8", Route::ok(m3u8(&["0.ts", "1.ts", "2.ts"], true)));
}

/// 介面命令在一般執行緒 (沒有 tokio 環境) 呼叫 add / confirm，因此這裡刻意不用 `#[tokio::test]`。
#[test]
fn downloads_and_packages_from_plain_thread() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    serve_vod(&server);
    // 第 2 片原音已失效，只剩消音版
    server.set("/1.ts", Route::status(403));
    server.set("/1-muted.ts", Route::ok(media().sound[1].clone()));
    server.set("/index.m3u8", Route::ok(m3u8(&["0.ts", "1-muted.ts", "2.ts"], true)));

    let mgr = manager(&dir.0);
    let id = mgr.add(server.url("/index.m3u8"), false, String::new(), "測試影片".into(), false);
    let job = wait_job(&mgr, JobState::Confirm);
    let report = job.report.unwrap();
    assert_eq!((report.total, report.marked, report.recovered, report.locked_count), (3, 1, 0, 1));
    let details = mgr.job_details(id).unwrap();
    assert!(details.directory.ends_with("未分類"));
    assert!(details.free_bytes.is_some());

    mgr.confirm(id, "測試影片".into()).unwrap();
    let job = wait_job(&mgr, JobState::Done);
    assert!(Path::new(&job.output).is_file());
    assert_eq!(job.message, "共 3 片，原音 2，消音版 1");
    assert!(!job.has_work);
    assert_eq!(std::fs::read_dir(dir.0.join("temp")).unwrap().count(), 0, "完成後應清掉暫存");

    mgr.clear_done();
    assert!(mgr.snapshot().jobs.is_empty());
    assert!(Path::new(&job.output).is_file(), "清除清單不能刪除影片");
}

#[test]
fn resumes_leftover_without_downloading_finished_segments() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    serve_vod(&server);
    let extra = serde_json::json!({ "source": server.url("/index.m3u8"), "video_id": "", "auto": true });
    let mut work = files::WorkFolder::create(
        &dir.0.join("temp"),
        "中斷的影片",
        "",
        extra.as_object().unwrap().clone(),
    )
    .unwrap();
    std::fs::write(work.path.join("seg_000000.ts"), &media().sound[0]).unwrap();
    std::fs::write(work.path.join("seg_000001.ts"), vec![0u8; 4096]).unwrap(); // 斷電造成的全零檔
    work.release();

    let mgr = manager(&dir.0);
    mgr.load_leftovers(true);
    let job = wait_job(&mgr, JobState::Done);
    assert_eq!(job.message, "共 3 片，原音 3，消音版 0");
    assert_eq!(server.downloads("/0.ts"), 0, "已完成的分片不應重抓");
    assert_eq!(server.downloads("/1.ts"), 1, "損壞的分片要重抓");
}

#[test]
fn shutdown_keeps_downloaded_segments_for_next_start() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    serve_vod(&server);
    let slow = Route { chunk_delay: Duration::from_secs(2), ..Route::ok(media().sound[2].clone()) };
    server.set("/2.ts", slow);
    let mgr = manager(&dir.0);
    let id = mgr.add(server.url("/index.m3u8"), false, String::new(), "關閉測試".into(), false);
    wait_job(&mgr, JobState::Confirm);
    mgr.confirm(id, String::new()).unwrap();
    let deadline = Instant::now() + Duration::from_secs(10);
    while mgr.snapshot().jobs[0].stats.done < 2 {
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(20));
    }
    let started = Instant::now();
    tauri::async_runtime::block_on(mgr.shutdown());
    assert!(started.elapsed() < Duration::from_secs(5));
    assert!(!mgr.has_active_jobs());

    let leftovers = files::find_leftovers(&[dir.0.join("temp")]);
    assert_eq!(leftovers.len(), 1, "結束後必須釋放鎖定");
    assert_eq!(leftovers[0].segment_files().len(), 2);
}

#[test]
fn discard_removes_only_temporary_files() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    serve_vod(&server);
    server.set("/2.ts", Route { chunk_delay: Duration::from_secs(1), ..Route::ok(media().sound[2].clone()) });
    let mgr = manager(&dir.0);
    let id = mgr.add(server.url("/index.m3u8"), false, String::new(), "刪除測試".into(), false);
    wait_job(&mgr, JobState::Confirm);
    mgr.confirm(id, String::new()).unwrap();
    wait_job_id(&mgr, id, JobState::Running);
    assert_eq!(mgr.discard(id), Ok(false), "進行中的任務不能刪除");
    mgr.request_stop(id);
    let job = wait_job(&mgr, JobState::Paused);
    assert!(job.has_work);
    assert_eq!(mgr.discard(id), Ok(true));
    assert!(mgr.snapshot().jobs.is_empty());
    assert_eq!(std::fs::read_dir(dir.0.join("temp")).unwrap().count(), 0);
}

/// 逾時是指「多久沒收到資料」：總時間超過上限但持續有進度的下載不能被中斷 (限速時很常見)。
#[tokio::test]
async fn slow_but_steady_download_does_not_time_out() {
    let server = MockServer::start();
    server.set("/slow.ts", Route { chunk_delay: Duration::from_millis(300), ..Route::ok(vec![7u8; 8000]) });
    let received = Arc::new(Mutex::new(0usize));
    let status = HttpClient::new(1)
        .download_stream(&server.url("/slow.ts"), &CancellationToken::new(), |chunk| {
            *received.lock() += chunk.len();
            async { Ok(()) }
        })
        .await
        .unwrap();
    assert_eq!((status, *received.lock()), (200, 8000));
}

#[tokio::test]
async fn probe_falls_back_when_range_is_rejected() {
    let server = MockServer::start();
    server.set("/a.ts", Route { reject_range: true, ..Route::ok(vec![1u8; 500]) });
    server.set("/b.ts", Route::ok(vec![1u8; 700]));
    let (client, cancel) = (HttpClient::new(5), CancellationToken::new());
    assert_eq!(client.probe(&server.url("/a.ts"), &cancel).await.unwrap(), (200, 500));
    assert_eq!(client.probe(&server.url("/b.ts"), &cancel).await.unwrap(), (206, 700));
    assert_eq!(client.probe(&server.url("/none.ts"), &cancel).await.unwrap().0, 404);
}

#[tokio::test]
async fn network_errors_do_not_expose_signed_urls() {
    let server = MockServer::start();
    server.set("/x.m3u8?token=secret", Route::status(403));
    let client = HttpClient::new(5);
    let http = client.get(&server.url("/x.m3u8?token=secret"), &[], None).await.unwrap_err();
    let network = client.get("http://127.0.0.1:9/x?token=secret", &[], None).await.unwrap_err();
    assert!(http.to_string().starts_with("HTTP 錯誤 403"));
    assert!(network.to_string().starts_with("網路錯誤"));
    assert!(!http.to_string().contains("secret") && !network.to_string().contains("secret"));
}

/// 直播途中授權過期：換發後的新片段要帶新的 query，不能沿用舊的。
#[tokio::test]
async fn live_refresh_uses_new_query_for_new_segments() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    server.set("/live.m3u8?t=old", Route::status(403));
    server.set("/live.m3u8?t=new", Route::ok(m3u8(&["0.ts", "1.ts"], true)));
    server.set("/0.ts?t=old", Route::ok(media().sound[0].clone()));
    server.set("/1.ts?t=new", Route::ok(media().sound[1].clone()));

    let mut start = playlist::parse(&m3u8(&["0.ts"], false), &server.url("/live.m3u8?t=old")).unwrap();
    playlist::apply_query(&mut start, "t=old");
    let new_url = server.url("/live.m3u8?t=new");
    let client = HttpClient::new(5);
    let feed = LiveFeed::new(
        client.clone(),
        &start,
        0.05,
        Some(Arc::new(move || {
            let url = new_url.clone();
            Box::pin(async move { RefreshOutcome::NewUrl { url, inherited_query: "t=new".into() } })
        })),
    );
    let downloader = Downloader {
        client,
        folder: dir.0.clone(),
        workers: 2,
        attempts: 2,
        backoff_secs: 0.01,
        network_down_secs: 10,
        max_lost: 5,
        background: false,
        limiter: None,
    };
    let outcome = downloader.run(start.segments, Some(feed), CancellationToken::new(), |_| {}).await;
    assert_eq!(outcome.reason, StopReason::Completed);
    assert!(outcome.feed_ended);
    assert_eq!(outcome.segments.len(), 2);
    assert!(outcome.segments.iter().all(|s| s.state == SegmentState::Done));
}

#[test]
fn one_invalid_setting_does_not_reset_the_others() {
    let dir = TempDir::new();
    let path = dir.0.join("settings.json");
    std::fs::write(
        &path,
        r#"{"save_dir":"D:\\VOD","workers":"很多","limit_mb":5,"handled":["1","2"],"unknown":1,
            "streamers":[{"login":"a","vod":true,"since":"2026-12-25T00:00:00+00:00"},{"name":"壞資料"}]}"#,
    )
    .unwrap();
    let s = SettingsStore::load(path).snapshot();
    assert_eq!((s.save_dir.as_str(), s.workers, s.limit_mb), ("D:\\VOD", 16, 5.0));
    assert_eq!(s.handled, ["1", "2"]);
    assert_eq!(s.streamers.len(), 1);
    assert!(s.streamers[0].record && s.streamers[0].vod);
}

#[test]
fn plaintext_token_is_encrypted_in_settings_and_backup() {
    let dir = TempDir::new();
    let path = dir.0.join("settings.json");
    let plain = r#"{"auth_token":"plain-secret"}"#;
    std::fs::write(&path, plain).unwrap();
    std::fs::write(dir.0.join("settings.json.bak"), plain).unwrap();
    assert_eq!(SettingsStore::load(path.clone()).auth_token(), "plain-secret");
    for file in [path, dir.0.join("settings.json.bak")] {
        let text = std::fs::read_to_string(file).unwrap();
        assert!(text.contains("dpapi:") && !text.contains("plain-secret"));
    }
}
