//! 自動錄製、自動抓 VOD、訂閱限定改錄、重開機續傳等完整流程 (模擬 Twitch)。

mod common;

use common::*;
use livekeeper_lib::files::{self, WorkFolder};
use livekeeper_lib::jobs::{JobState, Manager, SettingsStore, Streamer};
use livekeeper_lib::system::GameMonitor;
use serde_json::json;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

fn setup() -> (TempDir, MockServer, Arc<Manager>) {
    let (dir, server) = (TempDir::new(), MockServer::start());
    let mgr = manager_with(&dir.0, Some(&server), idle_game());
    (dir, server, mgr)
}

fn watch(mgr: &Manager, login: &str, record: bool, vod: bool, since: &str) {
    mgr.settings
        .update(|s| s.streamers.push(Streamer { login: login.into(), name: String::new(), record, vod, since: since.into() }))
        .unwrap();
}

fn check(mgr: &Arc<Manager>) {
    tauri::async_runtime::block_on(mgr.check_streamers()).unwrap();
}

fn video_ids(mgr: &Manager) -> Vec<String> {
    let mut ids: Vec<String> = mgr.snapshot().jobs.into_iter().map(|j| j.video_id).collect();
    ids.sort();
    ids
}

/// 建立一個「上次執行到一半」的暫存資料夾，已下載前 `done` 片。
fn leftover(dir: &Path, name: &str, source: &str, video_id: &str, kind: &str, live: bool, done: usize) {
    let extra = json!({ "source": source, "video_id": video_id, "auto": true, "live": live, "stream_kind": kind });
    let mut work = WorkFolder::create(&dir.join("temp"), name, "分類", extra.as_object().unwrap().clone()).unwrap();
    for n in 0..done {
        std::fs::write(work.path.join(format!("seg_{n:06}.ts")), &media().sound[n]).unwrap();
    }
    work.release();
}

fn assert_temp_empty(dir: &TempDir) {
    assert_eq!(std::fs::read_dir(dir.0.join("temp")).unwrap().count(), 0, "完成後應清掉暫存");
}

#[test]
fn manual_queue_uses_stream_titles_and_channel_folders() {
    let (dir, server, mgr) = setup();
    server.publish_vod("1", 3);
    server.publish_vod("2", 3);
    server.twitch.lock().missing.push("404");
    let first = mgr.add("twitch.tv/videos/1".into(), false, String::new(), String::new(), false);
    let second = mgr.add("twitch.tv/videos/2".into(), false, String::new(), String::new(), false);
    assert_eq!(wait_job_id(&mgr, first, JobState::Confirm).name, "2026-12-25 頻道 - 標題 1");
    wait_job_id(&mgr, second, JobState::Confirm);
    mgr.confirm(first, "2026-12-25 頻道 - 標題 1".into()).unwrap();
    mgr.confirm(second, "自訂 & 名稱".into()).unwrap();
    let folder = dir.0.join("out").join("頻道");
    assert_eq!(Path::new(&wait_job_id(&mgr, first, JobState::Done).output), folder.join("2026-12-25 頻道 - 標題 1.mp4"));
    assert_eq!(Path::new(&wait_job_id(&mgr, second, JobState::Done).output), folder.join("自訂 & 名稱.mp4"));
    assert_temp_empty(&dir);

    let bad = mgr.add("twitch.tv/videos/404".into(), false, String::new(), String::new(), false);
    assert!(wait_job_id(&mgr, bad, JobState::Error).message.contains("找不到"));
}

#[test]
fn records_live_channels_and_new_vods_only_once() {
    let (_dir, server, mgr) = setup();
    for id in ["10", "11", "20"] {
        server.publish_vod(id, 2);
    }
    let video = |id, recording, day: u32| (id, recording, format!("2026-12-{day:02}T12:00:00Z"));
    server.twitch.lock().channels = vec![
        Channel { login: "rec", name: "Rec", online: true, stream_id: "1", videos: vec![video("10", true, 25)] },
        Channel { login: "vod", name: "Vod", videos: vec![video("20", false, 26), video("19", false, 20)], ..Default::default() },
        Channel { login: "off", name: "Off", online: true, stream_id: "2", videos: vec![video("11", true, 25)] },
    ];
    watch(&mgr, "rec", true, false, "");
    watch(&mgr, "vod", false, true, "2026-12-25T00:00:00+00:00");
    watch(&mgr, "off", false, false, "");
    check(&mgr);
    check(&mgr);
    assert_eq!(video_ids(&mgr), ["10", "20"], "不重複、不抓勾選前的舊片、不錄未勾選的");
    for job in mgr.snapshot().jobs {
        wait_job_id(&mgr, job.id, JobState::Done);
    }
    assert_eq!(mgr.snapshot().status["off"], "● 直播中");
    assert_eq!(mgr.settings.snapshot().streamers[0].name, "Rec", "顯示名稱會自動更新");
    mgr.clear_done();
    check(&mgr);
    assert!(mgr.snapshot().jobs.is_empty(), "已完成的不再重抓");
}

#[test]
fn records_public_stream_when_channel_has_no_vod() {
    let (_dir, server, mgr) = setup();
    server.publish_stream("novod", 3, true);
    server.twitch.lock().channels =
        vec![Channel { login: "novod", name: "NoVod", online: true, stream_id: "999", videos: vec![] }];
    watch(&mgr, "novod", true, false, "");
    check(&mgr);
    check(&mgr);
    assert_eq!(video_ids(&mgr), ["live:novod:999"]);
    assert_eq!(mgr.snapshot().status["novod"], "● 直播中 (即時串流，無 VOD)");
    assert!(mgr.drain_events().iter().any(|e| e.title.contains("無 VOD") && e.level == "info"));
    assert_seconds(wait_job(&mgr, JobState::Done).output, 6.0);
    wait_until("標記為已處理", || mgr.settings.snapshot().handled == ["live:novod:999"]);

    mgr.settings.mark_handled("live:other:123");
    mgr.forget_live("novod");
    assert_eq!(mgr.settings.snapshot().handled, ["live:other:123"], "只忘記指定的實況主");
}

#[test]
fn subscriber_only_vod_falls_back_to_public_stream() {
    let (_dir, server, mgr) = setup();
    server.publish_stream("subonly", 3, true);
    {
        let mut twitch = server.twitch.lock();
        twitch.restricted.push("555");
        twitch.channels = vec![Channel {
            login: "subonly",
            name: "SubOnly",
            online: true,
            stream_id: "777",
            videos: vec![("555", true, "2026-12-25T12:00:00Z".into())],
        }];
    }
    watch(&mgr, "subonly", true, false, "");
    check(&mgr);
    let job = wait_job(&mgr, JobState::Done);
    assert_eq!(job.source, "https://www.twitch.tv/subonly");
    assert!(job.notice.contains("訂閱者限定"));
    assert!(mgr.snapshot().status["subonly"].contains("訂閱限定 VOD"));

    let manual = mgr.add("https://www.twitch.tv/videos/555".into(), false, String::new(), String::new(), false);
    let manual = wait_job_id(&mgr, manual, JobState::Error);
    assert!(manual.auth_needed && manual.message.contains("訂閱者限定"));
}

/// 無法換發網址但還沒確認關台時，不能當成錄完，否則後半段會永遠漏錄。
#[test]
fn expired_live_stream_is_not_marked_as_handled() {
    let (_dir, server, mgr) = setup();
    server.publish_stream("live", 2, false);
    server.twitch.lock().channels =
        vec![Channel { login: "live", name: "Live", online: true, stream_id: "1", videos: vec![] }];
    watch(&mgr, "live", true, false, "");
    check(&mgr);
    wait_until("錄到前兩片", || mgr.snapshot().jobs[0].stats.done == 2);
    server.set("/api/channel/hls/live.m3u8", Route::status(403));
    // 連續 20 次遭拒 (每 1.5 秒一次) 才會判定過期
    let job = wait_job_for(&mgr, JobState::Paused, Duration::from_secs(60));
    assert!(job.has_work, "已錄到的分片要保留");
    assert!(mgr.settings.snapshot().handled.is_empty());
}

#[test]
fn stream_going_offline_finishes_the_recording() {
    let (_dir, server, mgr) = setup();
    server.publish_stream("live", 2, false);
    server.twitch.lock().channels =
        vec![Channel { login: "live", name: "Live", online: true, stream_id: "1", videos: vec![] }];
    watch(&mgr, "live", true, false, "");
    check(&mgr);
    wait_until("錄到前兩片", || mgr.snapshot().jobs[0].stats.done == 2);
    server.publish_stream("live", 4, false);
    wait_until("跟上新片段", || mgr.snapshot().jobs[0].stats.done == 4);
    server.twitch.lock().channels[0].online = false;
    server.set("/api/channel/hls/live.m3u8", Route::status(403));
    assert_seconds(wait_job(&mgr, JobState::Done).output, 8.0);
}

#[test]
fn packaging_waits_until_the_game_ends() {
    let (dir, server) = (TempDir::new(), MockServer::start());
    server.publish_vod("1", 2);
    let playing = Arc::new(AtomicBool::new(true));
    let detect = playing.clone();
    let game = GameMonitor::with_detector(Arc::new(move || detect.load(Ordering::Relaxed)), Duration::from_secs(3));
    let mgr = manager_with(&dir.0, Some(&server), game);
    mgr.add("https://twitch.tv/videos/1".into(), true, "1".into(), String::new(), false);
    wait_job(&mgr, JobState::Packaging);
    std::thread::sleep(Duration::from_millis(800));
    let job = wait_job(&mgr, JobState::Packaging);
    assert!(job.message.contains("等待遊戲"));
    playing.store(false, Ordering::Relaxed);
    wait_job(&mgr, JobState::Done);
}

#[test]
fn stopped_job_can_be_merged_or_continued() {
    let (dir, server, mgr) = setup();
    server.publish_vod("1", 6);
    let slow = |delay| {
        for n in 3..6 {
            server.edit(&format!("/1/{n}.ts"), |r| r.chunk_delay = Duration::from_millis(delay));
        }
    };
    slow(1500);
    let mut ids = Vec::new();
    for name in ["合併", "繼續"] {
        let id = mgr.add("twitch.tv/videos/1".into(), false, String::new(), name.into(), false);
        wait_job_id(&mgr, id, JobState::Confirm);
        mgr.confirm(id, name.into()).unwrap();
        wait_until("下載 3 片", || mgr.snapshot().jobs.iter().any(|j| j.id == id && j.stats.done == 3));
        mgr.request_stop(id);
        wait_job_id(&mgr, id, JobState::Paused);
        ids.push(id);
    }
    slow(0);
    mgr.resume(ids[0], true).unwrap();
    assert_seconds(wait_job_id(&mgr, ids[0], JobState::Done).output, 6.0);
    mgr.resume(ids[1], false).unwrap();
    assert_seconds(wait_job_id(&mgr, ids[1], JobState::Done).output, 12.0);
    assert_temp_empty(&dir);
}

#[test]
fn unavailable_save_folder_keeps_the_job_for_retry() {
    let (dir, server, mgr) = setup();
    server.publish_vod("1", 2);
    let blocker = dir.0.join("file");
    std::fs::write(&blocker, "").unwrap();
    mgr.settings.update(|s| s.save_dir = blocker.join("x").to_string_lossy().into()).unwrap();
    let id = mgr.add("twitch.tv/videos/1".into(), false, String::new(), String::new(), false);
    wait_job(&mgr, JobState::Confirm);
    mgr.confirm(id, "a".into()).unwrap();
    assert!(wait_job(&mgr, JobState::Error).message.contains("儲存位置"));
    mgr.settings.update(|s| s.save_dir = dir.0.join("out").to_string_lossy().into()).unwrap();
    mgr.resume(id, false).unwrap();
    wait_job(&mgr, JobState::Done);
}

#[test]
fn restart_during_live_vod_continues_without_downloading_again() {
    let (dir, server, mgr) = setup();
    server.publish_vod("777", 6);
    leftover(&dir.0, "直播不重複", "https://www.twitch.tv/chan", "777", "vod", true, 3);
    mgr.load_leftovers(true);
    let job = wait_job(&mgr, JobState::Done);
    assert_seconds(&job.output, 12.0);
    assert!(job.output.contains("分類"), "重啟後仍放進原本的分類");
    assert_eq!(server.downloads("/777/0.ts"), 0);
    assert_eq!(server.downloads("/777/5.ts"), 1);
}

/// 關機期間已關台：頻道查不到直播，仍要用影片編號補齊完整 VOD。
#[test]
fn restart_after_stream_ended_completes_the_full_vod() {
    let (dir, server, mgr) = setup();
    server.publish_vod("888", 5);
    leftover(&dir.0, "關台補完", "https://www.twitch.tv/offline", "888", "vod", true, 2);
    mgr.load_leftovers(true);
    assert_seconds(wait_job(&mgr, JobState::Done).output, 10.0);
    assert_temp_empty(&dir);
}

/// 即時串流的新清單會從 0 重新編號，續錄時必須接在已錄好的片段後面，不能覆蓋。
#[test]
fn restart_during_public_stream_appends_new_segments() {
    let (dir, server, mgr) = setup();
    server.twitch.lock().channels =
        vec![Channel { login: "live", name: "Live", online: true, stream_id: "1", videos: vec![] }];
    server.publish_stream("live", 3, false);
    leftover(&dir.0, "串流續錄", "https://www.twitch.tv/live", "live:live:1", "hls", true, 2);
    mgr.load_leftovers(true);
    wait_until("接續 3 片", || mgr.snapshot().jobs[0].stats.done == 5);
    server.twitch.lock().channels[0].online = false;
    server.set("/api/channel/hls/live.m3u8", Route::status(403));
    assert_seconds(wait_job(&mgr, JobState::Done).output, 10.0);
}

#[test]
fn restart_without_network_retries_until_it_is_back() {
    let (dir, server, mgr) = setup();
    server.publish_vod("999", 4);
    server.twitch.lock().outages = 2;
    leftover(&dir.0, "開機斷網", "https://www.twitch.tv/videos/999", "999", "vod", false, 1);
    mgr.load_leftovers(true);
    assert_seconds(wait_job(&mgr, JobState::Done).output, 8.0);
    assert_eq!(server.twitch.lock().queries, 3);
}

#[test]
fn leftover_without_source_can_still_be_merged() {
    let (dir, _server, mgr) = setup();
    leftover(&dir.0, "舊版 & 殘留", "", "", "", false, 3);
    mgr.load_leftovers(true);
    let job = wait_job(&mgr, JobState::Paused);
    assert!(job.leftover);
    mgr.resume(job.id, true).unwrap();
    assert_seconds(wait_job(&mgr, JobState::Done).output, 6.0);
    assert_temp_empty(&dir);
}

#[test]
fn moving_jobs_changes_the_queue_order() {
    let (_dir, _server, mgr) = setup();
    let ids: Vec<u64> = (0..4).map(|n| mgr.add(format!("無效 {n}"), false, String::new(), String::new(), false)).collect();
    let order = || mgr.snapshot().jobs.iter().map(|j| j.id).collect::<Vec<_>>();
    let [a, b, c, d] = ids[..] else { unreachable!() };
    assert!(mgr.move_jobs(&[b, d], -1));
    assert_eq!(order(), [b, a, d, c]);
    assert!(mgr.move_jobs(&[b, d], 1));
    assert_eq!(order(), [a, b, c, d]);
    assert!(!mgr.move_jobs(&[a], -1) && !mgr.move_jobs(&[d], 1));
}

#[test]
fn saved_token_is_reported_only_when_twitch_rejects_it() {
    let (_dir, server, mgr) = setup();
    mgr.settings.update(|s| s.auth_token = "  OAuth abc  ".into()).unwrap();
    let check = || tauri::async_runtime::block_on(mgr.check_saved_auth());
    check();
    assert_eq!(server.twitch.lock().last_authorization, "OAuth abc");
    assert!(!mgr.snapshot().auth_expired);
    server.twitch.lock().outages = 1;
    check();
    assert!(!mgr.snapshot().auth_expired, "連線失敗不能當成授權失效");
    server.twitch.lock().invalid_token = true;
    check();
    assert!(mgr.snapshot().auth_expired);
    mgr.on_auth_changed();
    assert!(!mgr.snapshot().auth_expired);
}

#[test]
fn channel_folders_stay_stable_after_renames() {
    let dir = TempDir::new();
    let path = dir.0.join("settings.json");
    let settings = SettingsStore::load(path.clone());
    settings
        .update(|s| s.streamers.push(Streamer { login: "known".into(), name: "清單名稱".into(), record: true, vod: false, since: String::new() }))
        .unwrap();
    assert_eq!(settings.channel_folder("abc", "小明/台"), "小明_台");
    assert_eq!(settings.channel_folder("abc", "改名後"), "小明_台");
    assert_eq!(settings.channel_folder("xyz", "小明/台"), "小明_台 (xyz)", "同名的不同帳號分開放");
    assert_eq!(settings.channel_folder("known", "known"), "清單名稱");
    assert_eq!(settings.channel_folder("temp", "temp"), "temp");
    assert_eq!(settings.channel_folder("temp", "正式名稱"), "正式名稱", "只有帳號時不定案");
    assert_eq!(settings.channel_folder("", ""), "未分類");
    assert_eq!(SettingsStore::load(path).snapshot().folders["abc"], "小明_台");
}

#[test]
fn damaged_settings_recover_from_backup_files() {
    for suffix in [".bak", ".tmp"] {
        let dir = TempDir::new();
        let path = dir.0.join("settings.json");
        std::fs::write(&path, [0u8; 675]).unwrap(); // 斷電後的全零檔
        std::fs::write(dir.0.join(format!("settings.json{suffix}")), r#"{"save_dir":"E:\\VOD","streamers":[{"login":"a"}]}"#).unwrap();
        let recovered = SettingsStore::load(path.clone()).snapshot();
        assert_eq!((recovered.save_dir.as_str(), recovered.streamers.len()), ("E:\\VOD", 1), "{suffix}");
        assert!(dir.0.join("settings.json.bad").exists());
        assert!(files::read_json_object(&path).is_some());
    }
}

#[test]
fn old_game_limit_setting_is_converted() {
    for (old, expected) in [(5, ("game", 5.0)), (0, ("off", 3.0))] {
        let dir = TempDir::new();
        let path = dir.0.join("settings.json");
        std::fs::write(&path, json!({ "game_limit_mb": old }).to_string()).unwrap();
        let loaded = SettingsStore::load(path).snapshot();
        assert_eq!((loaded.limit_mode.as_str(), loaded.limit_mb), expected);
    }
}
