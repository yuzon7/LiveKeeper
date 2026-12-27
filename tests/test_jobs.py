import json
import os
import shutil
import tempfile
import threading
import unittest
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from unittest import mock as _mock

from tests.mock import FFMPEG, MockServer, Route, duration, m3u8, media, wait_for
from vodlib import files, jobs as J
from vodlib.net import Client, NetworkError
from vodlib.twitch import ArchivedVideo, Channel, RestrictedVodError, Twitch, TwitchError, VideoInfo


class FakeGame:
    playing = False


class FakeTwitch(Twitch):
    def __init__(self, base):
        super().__init__(Client(timeout=3), gql_url=base + "/gql")
        self.base, self.found = base, []
        self.video_error = None
        self.live_error = None
        self.video_calls = []

    def video(self, video_id):
        self.video_calls.append(video_id)
        if self.video_error:
            err = self.video_error
            raise err
        if video_id == "404":
            raise TwitchError("找不到這支影片")
        if video_id == "999999999":
            raise RestrictedVodError("此 VOD 為訂閱者限定或無觀看權限 (999999999)")
        return f"{self.base}/{video_id}/a.m3u8", VideoInfo(
            "標題 " + video_id, "頻道", "chan",
            datetime(2026, 12, 25, 12, tzinfo=timezone.utc),
            vod_id=str(video_id), is_live_hls=False,
        )

    def stream(self, login):
        info = VideoInfo(
            "即時直播 " + login, login, login,
            datetime(2026, 12, 25, 12, tzinfo=timezone.utc),
            recording=True, is_live_hls=True,
        )
        return f"{self.base}/live_{login}/a.m3u8", info

    def live(self, login):
        if self.live_error:
            raise self.live_error
        channel = next((c for c in self.found if c.login == login), None)
        recording = next((v for v in (channel.videos if channel else []) if v.recording), None)
        if recording and recording.id != "restricted":
            return self.video(recording.id)
        url, info = self.stream(login)
        info.sub_only_vod = bool(recording and recording.id == "restricted")
        return url, info

    def channels(self, logins):
        return self.found


class JobsTest(unittest.TestCase):
    def setUp(self):
        self.mock = MockServer()
        self.addCleanup(self.mock.close)
        self.root = tempfile.mkdtemp(prefix="vodjobs_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.settings = J.Settings.load(os.path.join(self.root, "settings.json"))
        self.settings.save_dir, self.temp = os.path.join(self.root, "out"), os.path.join(self.root, "temp")
        os.mkdir(self.temp)
        self.manager = self.make_manager()
        self.addCleanup(lambda: self.manager.shutdown())

    def make_manager(self, **kwargs):
        manager = J.Manager(self.settings, FFMPEG, FakeTwitch(self.mock.base), FakeGame(), temp_root=self.temp, **kwargs)
        return manager

    def publish(self, video, count=3, live=False, **options):
        data = media()
        for n in range(count):
            self.mock.routes[f"/{video}/{n}.ts"] = Route(data[f"v{n}.ts"], **options)
        self.mock.add(f"/{video}/a.m3u8", body=m3u8(*(f"{n}.ts" for n in range(count)), live=live, seconds=2))

    def wait(self, job, state, seconds=20):
        self.assertTrue(wait_for(lambda: job.state == state, seconds), f"狀態停在 {job.state}: {job.message}")

    def outputs(self):
        return sorted(os.listdir(self.settings.save_dir)) if os.path.isdir(self.settings.save_dir) else []

    def test_manual_queue_and_titles(self):
        self.publish("1")
        self.publish("2")
        first, second = (self.manager.add(f"twitch.tv/videos/{n}") for n in (1, 2))
        self.wait(first, J.CONFIRM)
        self.wait(second, J.CONFIRM)
        self.assertEqual(first.name, "2026-12-25 頻道 - 標題 1", "自動以直播標題命名")
        self.manager.confirm(first, first.name)
        self.manager.confirm(second, "自訂 & 名稱")
        self.wait(first, J.DONE)
        self.wait(second, J.DONE)
        self.assertEqual(self.outputs(), ["頻道"], "影片依實況主分資料夾")
        self.assertEqual(sorted(os.listdir(os.path.join(self.settings.save_dir, "頻道"))),
                         ["2026-12-25 頻道 - 標題 1.mp4", "自訂 & 名稱.mp4"])
        self.assertEqual(os.listdir(self.temp), [], "暫存已清理")
        bad = self.manager.add("twitch.tv/videos/404")
        self.wait(bad, J.ERROR)
        self.assertIn("找不到", bad.message)

    def test_stop_then_resume_keep_or_discard(self):
        self.settings.by_channel = False
        self.publish("1", count=6)
        for n in range(3, 6):
            self.mock.routes[f"/1/{n}.ts"].slow = 10
        jobs = {}
        for action in ("resume", "keep", "discard"):
            job = jobs[action] = self.manager.add("twitch.tv/videos/1")
            self.wait(job, J.CONFIRM)
            self.manager.confirm(job, action)
            self.assertTrue(wait_for(lambda: sum(s.state == "done" for s in job.segments) == 3))
            self.manager.request_stop(job)
            self.wait(job, J.PAUSED, 3)
        self.manager.resume(jobs["keep"], keep_only=True)
        self.wait(jobs["keep"], J.DONE)
        self.assertAlmostEqual(duration(jobs["keep"].output), 6, delta=0.3)
        self.assertTrue(self.manager.discard(jobs["discard"]))
        for n in range(3, 6):
            self.mock.routes[f"/1/{n}.ts"].slow = 0
        self.manager.resume(jobs["resume"])
        self.wait(jobs["resume"], J.DONE)
        self.assertAlmostEqual(duration(jobs["resume"].output), 12, delta=0.3)
        self.assertEqual((self.outputs(), os.listdir(self.temp)), (["keep.mp4", "resume.mp4"], []))

    def test_auto_record_and_vod(self):
        now = datetime.now(timezone.utc)
        self.publish("10")
        self.publish("11")
        self.publish("20")
        self.settings.streamers = [J.Streamer("rec", record=True), J.Streamer("vod", record=False, vod=True, since=now.isoformat()),
                                   J.Streamer("off", record=False)]
        self.manager.twitch.found = [
            Channel("rec", "Rec", True, [ArchivedVideo("10", True, now)]),
            Channel("vod", "Vod", False, [ArchivedVideo("20", False, now + timedelta(hours=1)),
                                          ArchivedVideo("19", False, now - timedelta(days=1))]),
            Channel("off", "Off", True, [ArchivedVideo("11", True, now)])]
        self.manager.check_streamers()
        self.manager.check_streamers()
        self.assertEqual(sorted(j.video_id for j in self.manager.jobs), ["10", "20"], "不重複、不抓勾選前的舊片、不錄未勾選的")
        for job in self.manager.jobs:
            self.wait(job, J.DONE)
        self.manager.jobs.clear()
        self.manager.check_streamers()
        self.assertEqual(self.manager.jobs, [], "已完成的不再重抓")
        with open(self.settings._path, encoding="utf-8") as source:
            self.assertEqual(sorted(json.load(source)["handled"]), ["10", "20"])
        self.assertEqual(self.manager.status["off"], "● 直播中")

    def test_auto_record_live_without_vod(self):
        self.publish("live_novod", count=3, live=False)
        self.settings.streamers = [J.Streamer("novod", record=True)]
        self.manager.twitch.found = [Channel("novod", "NoVod", True, [], stream_id="999")]
        self.manager.check_streamers()
        self.manager.check_streamers()
        self.assertEqual(self.manager.status["novod"], "● 直播中 (即時串流，無 VOD)")
        self.assertEqual([j.video_id for j in self.manager.jobs], ["live:novod:999"])
        self.assertEqual(self.manager.jobs[0].source, "https://www.twitch.tv/novod")
        self.assertTrue(any("無 VOD" in title and "無法回抓" in text and level == "info"
                            for title, text, _job, level in self.manager.events))
        self.wait(self.manager.jobs[0], J.DONE)
        with open(self.settings._path, encoding="utf-8") as source:
            self.assertEqual(json.load(source)["handled"], ["live:novod:999"])
        self.settings.mark_handled("live:other:123")
        self.manager.forget_live("novod")
        self.assertEqual(self.settings.handled, ["live:other:123"])

    def test_auto_record_restricted_vod_falls_back_to_stream(self):
        now = datetime.now(timezone.utc)
        self.publish("live_subonly", count=3, live=False)
        self.settings.streamers = [J.Streamer("subonly", record=True)]
        self.manager.twitch.found = [Channel("subonly", "SubOnly", True, [ArchivedVideo("restricted", True, now)], stream_id="777")]
        self.manager.check_streamers()
        self.assertEqual(len(self.manager.jobs), 1)
        job = self.manager.jobs[0]
        self.assertEqual(job.source, "https://www.twitch.tv/subonly")
        self.wait(job, J.DONE)
        self.assertIn("subonly", self.manager.restricted_channels)
        self.assertIn("訂閱限定 VOD", self.manager.status["subonly"])
        self.assertIn("訂閱者限定", job.notice)
        self.manager.on_auth_changed()
        self.assertNotIn("subonly", self.manager.restricted_channels)

        manual = self.manager.add("https://www.twitch.tv/videos/999999999")
        self.wait(manual, J.ERROR)
        self.assertTrue(manual.auth_needed)
        self.assertIn("訂閱者限定", manual.message)

    def test_packaging_waits_for_game(self):
        self.publish("1")
        self.manager.game.playing = True
        job = self.manager.add("https://twitch.tv/videos/1", auto=True, video_id="1")
        self.wait(job, J.PACKAGING)
        self.assertFalse(wait_for(lambda: job.state == J.DONE, 1), "遊戲中不封裝")
        self.assertIn("等待遊戲", job.message)
        self.manager.game.playing = False
        self.wait(job, J.DONE)

    def test_leftovers_can_be_merged_after_restart(self):
        self.publish("1", count=4)
        self.mock.routes["/1/3.ts"].slow = 10
        job = self.manager.add("twitch.tv/videos/1")
        self.wait(job, J.CONFIRM)
        self.manager.confirm(job, "中斷 & 續")
        self.assertTrue(wait_for(lambda: sum(s.state == "done" for s in job.segments) == 3))
        self.manager.shutdown()
        with open(os.path.join(job.work.path, files.INFO_NAME), "w", encoding="utf-8") as output:
            json.dump({"name": "中斷 & 續", "folder": "chan"}, output)          # 只記到帳號的情況
        self.settings.streamers = [J.Streamer("chan", "頻道")]
        self.settings.folders = {}
        self.manager = self.make_manager()
        self.manager.load_leftovers()
        self.assertEqual([(j.name, j.state) for j in self.manager.jobs], [("中斷 & 續", J.PAUSED)])
        job = self.manager.jobs[0]
        self.manager.resume(job, keep_only=True)
        self.wait(job, J.DONE)
        self.assertAlmostEqual(duration(job.output), 6, delta=0.3)
        self.assertEqual(os.path.dirname(job.output), os.path.join(self.settings.save_dir, "頻道"), "重啟後仍放進原本的分類")
        self.assertEqual(os.listdir(self.temp), [])

    def test_leftover_auto_resumes_after_restart(self):
        self.settings.by_channel = False
        self.publish("1", count=6)
        for n in range(3, 6):
            self.mock.routes[f"/1/{n}.ts"].slow = 10
        job = self.manager.add("twitch.tv/videos/1")
        self.wait(job, J.CONFIRM)
        self.manager.confirm(job, "自動續傳測試")
        self.assertTrue(wait_for(lambda: sum(s.state == "done" for s in job.segments) == 3))
        self.manager.shutdown()
        for n in range(3, 6):
            self.mock.routes[f"/1/{n}.ts"].slow = 0
        self.manager = self.make_manager()
        self.manager.load_leftovers()
        self.assertEqual(len(self.manager.jobs), 1)
        resumed = self.manager.jobs[0]
        self.assertFalse(resumed.leftover)
        self.wait(resumed, J.DONE)
        self.assertAlmostEqual(duration(resumed.output), 12, delta=0.3)
        self.assertEqual(self.outputs(), ["自動續傳測試.mp4"])
        self.assertEqual(os.listdir(self.temp), [])

    def test_move_jobs_reorders_queue(self):
        a, b, c, d = (J.Job(name=n) for n in ("A", "B", "C", "D"))
        self.manager.jobs = [a, b, c, d]
        self.assertTrue(self.manager.move_jobs([b.id, d.id], -1))
        self.assertEqual([j.name for j in self.manager.jobs], ["B", "A", "D", "C"])
        self.assertTrue(self.manager.move_jobs([b.id, d.id], 1))
        self.assertEqual([j.name for j in self.manager.jobs], ["A", "B", "C", "D"])
        self.assertFalse(self.manager.move_jobs([a.id], -1))
        self.assertFalse(self.manager.move_jobs([d.id], 1))
        # 下載名額會依序列順序選取第一個 WAITING 的非直播任務
        a.state = b.state = J.WAITING
        self.manager.move_jobs([b.id], -1)
        self.assertFalse(self.manager._try_acquire_download_slot(a))
        self.assertTrue(self.manager._try_acquire_download_slot(b))
        self.manager._download_active = None

    def test_missing_save_folder_keeps_segments(self):
        self.publish("1")
        blocker = os.path.join(self.root, "file")
        open(blocker, "w").close()
        self.settings.save_dir = os.path.join(blocker, "x")
        job = self.manager.add("twitch.tv/videos/1")
        self.wait(job, J.CONFIRM)
        self.manager.confirm(job, "a")
        self.wait(job, J.ERROR)
        self.assertIn("儲存位置", job.message)
        self.settings.save_dir = os.path.join(self.root, "out")
        self.manager.resume(job)
        self.wait(job, J.DONE)

    def test_channel_folders(self):
        folder = self.settings.channel_folder
        self.settings.streamers = [J.Streamer("known", "清單名稱")]
        self.assertEqual(folder("abc", "小明/台"), "小明_台")
        self.assertEqual(folder("abc", "改名後"), "小明_台", "改名後沿用原資料夾")
        self.assertEqual(folder("xyz", "小明/台"), "小明_台 (xyz)", "同名的不同帳號分開放")
        self.assertEqual(folder("known", "known"), "清單名稱", "標題查詢失敗時沿用清單名稱")
        self.assertEqual(folder("temp", "temp"), "temp")
        self.assertEqual(folder("temp", "正式名稱"), "正式名稱", "只有帳號時不定案")
        self.assertEqual(folder("", ""), J.UNSORTED)
        self.assertEqual(J.Settings.load(self.settings._path).folders["abc"], "小明_台")

    def test_limit_modes(self):
        s, manager = self.settings, self.manager
        s.limit_mb = 2.5
        results = {}
        for mode in ("game", "manual", "off"):
            s.limit_mode = mode
            for manager.game.playing in (False, True):
                results[mode, manager.game.playing] = manager.current_limit() / 1048576
        manager.game.playing = False
        self.assertEqual(results, {("game", False): 0, ("game", True): 2.5, ("manual", False): 2.5,
                                   ("manual", True): 2.5, ("off", False): 0, ("off", True): 0})
        for old, expected in ((5, ("game", 5)), (0, ("off", 3.0))):
            with open(s._path, "w") as output:
                json.dump({"game_limit_mb": old}, output)
            loaded = J.Settings.load(s._path)
            self.assertEqual((loaded.limit_mode, loaded.limit_mb), expected, "舊版設定沿用")

    def test_damaged_settings(self):
        path = os.path.join(self.root, "broken.json")
        with open(path, "w") as output:
            output.write("{oops")
        self.assertEqual(J.Settings.load(path).streamers, [])
        self.assertTrue(os.path.exists(path + ".bad"))

    def test_settings_recovers_from_bak_after_nul_corruption(self):
        path = os.path.join(self.root, "settings_bak.json")
        settings = J.Settings.load(path)
        settings.save_dir = r"E:\VOD"
        settings.streamers = [J.Streamer(login="roger9527", name="羅傑", record=True, vod=False)]
        settings.save()
        # 第二次儲存會將前一份合法設定寫入 settings_bak.json.bak
        settings.streamers.append(J.Streamer(login="sam1268", name="超負荷", record=True, vod=False))
        settings.save()
        self.assertTrue(os.path.exists(path + ".bak"))
        with open(path, "wb") as output:
            output.write(b"\x00" * 675)

        recovered = J.Settings.load(path)
        self.assertTrue(os.path.exists(path + ".bad"))
        self.assertEqual(recovered.save_dir, r"E:\VOD")
        self.assertEqual([s.login for s in recovered.streamers], ["roger9527"])
        self.assertEqual(files.read_json_dict(path)["save_dir"], r"E:\VOD")

    def test_settings_recovers_from_tmp_when_bak_missing(self):
        path = os.path.join(self.root, "settings_tmp.json")
        with open(path, "wb") as output:
            output.write(b"\x00" * 675)
        tmp_data = {
            "save_dir": r"D:\RecoveredVOD",
            "streamers": [{"login": "never_loses", "name": "NeVeR_LosEs", "record": True, "vod": False, "since": ""}],
        }
        with open(path + ".tmp", "w", encoding="utf-8") as output:
            json.dump(tmp_data, output, ensure_ascii=False)

        recovered = J.Settings.load(path)
        self.assertTrue(os.path.exists(path + ".bad"))
        self.assertEqual(recovered.save_dir, r"D:\RecoveredVOD")
        self.assertEqual([s.login for s in recovered.streamers], ["never_loses"])
        self.assertEqual(files.read_json_dict(path)["save_dir"], r"D:\RecoveredVOD")

    def test_workfolder_info_recovers_from_bak(self):
        work = files.WorkFolder.create(self.temp, "demo_title", folder_name="demo_chan")
        self.addCleanup(work.release)
        work.update_info(video_id="123456")
        info_path = os.path.join(work.path, files.INFO_NAME)
        self.assertTrue(os.path.exists(info_path + ".bak"))
        with open(info_path, "wb") as output:
            output.write(b"\x00" * 128)

        info = work.read_info()
        self.assertEqual(info.get("name"), "demo_title")
        self.assertEqual(info.get("folder"), "demo_chan")

    def test_leftover_live_vod_resumes_without_duplicating_segments(self):
        """Red 1a: 直播錄製 (有 VOD) 重開機時仍在播，應依片段索引對齊，不重複下載前段。"""
        self.settings.by_channel = False
        self.publish("777", count=6, live=False)
        data = media()
        work = files.WorkFolder.create(
            self.temp, "直播不重複", "",
            source="https://www.twitch.tv/chan", video_id="777", auto=True, live=True, stream_kind="vod",
        )
        for n in range(3):
            with open(os.path.join(work.path, f"seg_{n:06d}.ts"), "wb") as f:
                f.write(data[f"v{n}.ts"])
        work.release()
        before_0 = self.mock.count("/777/0.ts")
        self.manager.load_leftovers()
        self.assertEqual(len(self.manager.jobs), 1)
        job = self.manager.jobs[0]
        self.wait(job, J.DONE)
        self.assertEqual(self.mock.count("/777/0.ts"), before_0, "已下載的第 0 片不該重新下載")
        self.assertEqual([s.index for s in job.segments], [0, 1, 2, 3, 4, 5])
        self.assertAlmostEqual(duration(job.output), 12, delta=0.4)

    def test_leftover_ended_live_vod_completes_single_full_vod(self):
        """Red 1b: 電腦關機期間實況主已關台，重開機後應改用 video_id 補齊並合併成單支完整 VOD。"""
        self.settings.by_channel = False
        self.publish("888", count=5, live=False)
        data = media()
        work = files.WorkFolder.create(
            self.temp, "關台補完測試", "",
            source="https://www.twitch.tv/offline_chan", video_id="888", auto=True, live=True, stream_kind="vod",
        )
        for n in range(2):
            with open(os.path.join(work.path, f"seg_{n:06d}.ts"), "wb") as f:
                f.write(data[f"v{n}.ts"])
        work.release()
        # live() 若被呼叫會失敗（模擬已關台），但應該直接用 video("888") 補齊
        self.manager.twitch.live_error = TwitchError("offline_chan 目前沒有開台")
        self.manager.load_leftovers()
        job = self.manager.jobs[0]
        self.wait(job, J.DONE)
        self.assertIn("888", self.manager.twitch.video_calls)
        self.assertEqual(self.outputs(), ["關台補完測試.mp4"])
        self.assertAlmostEqual(duration(job.output), 10, delta=0.4)

    def test_leftover_retries_after_boot_network_outage(self):
        """Red 1c: 剛開機暫時斷網時，自動續傳應於背景退避重試，網路恢復後自動完成。"""
        self.settings.by_channel = False
        self.publish("999", count=4, live=False)
        data = media()
        work = files.WorkFolder.create(
            self.temp, "開機斷網續傳", "",
            source="https://www.twitch.tv/videos/999", video_id="999", auto=True, live=False, stream_kind="vod",
        )
        with open(os.path.join(work.path, "seg_000000.ts"), "wb") as f:
            f.write(data["v0.ts"])
        work.release()

        self.manager.shutdown()
        self.manager = self.make_manager(resume_retry_delays=(0.05, 0.05, 0.05))
        attempts = {"n": 0}
        orig_video = self.manager.twitch.video

        def flaky_video(vid):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise NetworkError("network unreachable")
            return orig_video(vid)

        self.manager.twitch.video = flaky_video
        self.manager.load_leftovers()
        job = self.manager.jobs[0]
        self.wait(job, J.DONE, seconds=10)
        self.assertEqual(attempts["n"], 3)
        self.assertAlmostEqual(duration(job.output), 8, delta=0.4)

    def test_live_hls_uses_fast_poll_interval(self):
        """Red 2: 無 VOD 公開即時串流應使用短輪詢間隔 (<= 4s)，而非 30s。"""
        from vodlib import playlist as pl
        job = J.Job(source="https://www.twitch.tv/novod", auto=True, video_id="live:novod:1")
        job.playlist = pl.Playlist("https://usher.ttvnw.net/api/channel/hls/novod.m3u8",
                                   target_duration=2.0, is_live_hls=True)
        self.assertLessEqual(J.Manager._live_poll_interval(job), 4.0)
        self.assertGreaterEqual(J.Manager._live_poll_interval(job), 1.5)

        vod_job = J.Job(source="https://www.twitch.tv/chan", auto=True, video_id="123")
        vod_job.playlist = pl.Playlist("https://usher.ttvnw.net/vod/123.m3u8",
                                       target_duration=10.0, is_live_hls=False)
        self.assertEqual(J.Manager._live_poll_interval(vod_job), 30)

    def test_live_expired_does_not_mark_handled(self):
        """Red 3: 直播途中遇到 403 過期且無法換發網址時，不得誤判完成或標記 handled。"""
        from vodlib import playlist as pl
        from vodlib.engine import Downloader
        from unittest import mock as _mock
        job = J.Job(source="https://www.twitch.tv/stilllive", auto=True, video_id="555")
        job.name = "live_exp"
        job.live = True
        job.playlist = pl.Playlist(self.mock.base + "/live/a.m3u8", [
            pl.Segment(index=0, start=0, duration=2, url=self.mock.base + "/live/0.ts",
                       mark="", candidates=[("plain", self.mock.base + "/live/0.ts")],
                       state="done", file="seg_000000.ts", size=500),
            pl.Segment(index=1, start=2, duration=2, url=self.mock.base + "/live/1.ts",
                       mark="", candidates=[("plain", self.mock.base + "/live/1.ts")],
                       state="unknown"),
        ], ended=False, is_live_hls=True)
        with _mock.patch.object(Downloader, "run", return_value="expired"), \
             _mock.patch.object(self.manager, "_refresh_live_url", return_value=None):
            with Client(timeout=2) as client:
                proceed = self.manager._download_with(client, job)
        self.assertFalse(proceed)
        self.assertEqual(job.state, J.PAUSED)
        self.assertNotIn("555", self.settings.handled)
        if job.work:
            job.work.release()

    def test_leftover_corrupt_nul_segment_is_redownloaded(self):
        """Red 6: 斷電後全 0x00 損壞的分片應在載入時被刪除並重新下載，避免毀損成品。"""
        self.settings.by_channel = False
        self.publish("666", count=4, live=False)
        data = media()
        work = files.WorkFolder.create(
            self.temp, "損壞分片重抓", "",
            source="https://www.twitch.tv/videos/666", video_id="666", auto=True, live=False, stream_kind="vod",
        )
        for n in range(2):
            with open(os.path.join(work.path, f"seg_{n:06d}.ts"), "wb") as f:
                f.write(data[f"v{n}.ts"])
        # 寫入一個全 0x00 的假分片 seg_000002.ts
        with open(os.path.join(work.path, "seg_000002.ts"), "wb") as f:
            f.write(b"\x00" * 4096)
        work.release()

        before_2 = self.mock.count("/666/2.ts")
        self.manager.load_leftovers()
        job = self.manager.jobs[0]
        self.wait(job, J.DONE)
        self.assertGreater(self.mock.count("/666/2.ts"), before_2, "損壞的第 2 片必須重新下載")
        self.assertAlmostEqual(duration(job.output), 8, delta=0.4)

    def test_settings_notify_mode_persistence_and_validation(self):
        path = os.path.join(self.root, "notify_settings.json")
        s = J.Settings.load(path)
        self.assertEqual(s.notify_mode, "errors")

        for mode in ("all", "off", "errors"):
            s.notify_mode = mode
            s.save()
            self.assertEqual(J.Settings.load(path).notify_mode, mode)

        with open(path, "w", encoding="utf-8") as f:
            json.dump({"notify_mode": "invalid_value"}, f)
        self.assertEqual(J.Settings.load(path).notify_mode, "errors")

        with open(path, "w", encoding="utf-8") as f:
            json.dump({}, f)
        self.assertEqual(J.Settings.load(path).notify_mode, "errors")

    def test_settings_rlock_thread_safety(self):
        path = os.path.join(self.root, "rlock_settings.json")
        s = J.Settings.load(path)
        self.assertIsInstance(s._lock, type(threading.RLock()))

        s.update_streamers(lambda items: items.append(J.Streamer("alpha", "Alpha")))
        snap = s.snapshot_streamers()
        self.assertEqual([x.login for x in snap], ["alpha"])
        snap.append(J.Streamer("mutated_copy"))
        self.assertEqual([x.login for x in s.snapshot_streamers()], ["alpha"])

        errors = []

        def worker(idx):
            try:
                for i in range(15):
                    s.update_streamers(lambda items, n=f"u{idx}_{i}": items.append(J.Streamer(n, n)))
                    _ = s.snapshot_streamers()
                    s.channel_folder(f"c{idx}_{i}", f"Chan {idx}_{i}")
                    s.mark_handled(f"live:u{idx}:{i}")
                    s.clear_live_handled(f"u{idx}")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        self.assertEqual(errors, [])

    def test_manager_notify_level_tagging(self):
        self.manager.events.clear()
        dummy = J.Job(name="dummy")
        self.manager.notify("公開通知", "內容", job=dummy, level="info")
        self.manager.notify("公開錯誤", "細節", job=dummy, level="error")
        self.assertEqual(self.manager.events, [
            ("公開通知", "內容", dummy, "info"),
            ("公開錯誤", "細節", dummy, "error"),
        ])

        self.manager.events.clear()
        bad = self.manager.add("twitch.tv/videos/404")
        self.wait(bad, J.ERROR)
        self.assertTrue(any(title == "任務失敗" and level == "error" for title, _text, _j, level in self.manager.events))

        self.manager.events.clear()
        self.publish("1")
        ok = self.manager.add("twitch.tv/videos/1", auto=True, video_id="1")
        self.wait(ok, J.DONE)
        self.assertTrue(any(title == "錄製完成" and level == "info" for title, _text, _j, level in self.manager.events))

    def test_low_disk_warning_during_download(self):
        from vodlib import playlist as pl
        from vodlib.engine import Downloader, Stats

        Usage = namedtuple("usage", ["total", "used", "free"])
        job = J.Job(source="https://www.twitch.tv/livechan", auto=True, video_id="321")
        job.name = "low_disk_live"
        job.live = True
        job.playlist = pl.Playlist(self.mock.base + "/live/a.m3u8", [
            pl.Segment(index=0, start=0, duration=2, url=self.mock.base + "/live/0.ts",
                       mark="", candidates=[("plain", self.mock.base + "/live/0.ts")],
                       state="done", file="seg_000000.ts", size=500),
        ], ended=False, is_live_hls=True)

        self.manager.DISK_CHECK_INTERVAL = 0.0
        self.manager.events.clear()

        def fake_run(_self, _should_abort, on_progress):
            on_progress(Stats(done=1, total=1))
            on_progress(Stats(done=1, total=1))
            return "completed"

        low_free = int(4.5 * 1024 ** 3)
        with _mock.patch.object(shutil, "disk_usage", return_value=Usage(100 * 1024 ** 3, 95 * 1024 ** 3, low_free)), \
             _mock.patch.object(Downloader, "run", fake_run):
            with Client(timeout=2) as client:
                proceed = self.manager._download_with(client, job)
        self.assertTrue(proceed)
        disk_events = [e for e in self.manager.events if e[0] == "磁碟空間不足警告"]
        self.assertEqual(len(disk_events), 1, "同一任務低磁碟空間只警告一次")
        title, text, ev_job, level = disk_events[0]
        self.assertIs(ev_job, job)
        self.assertEqual(level, "error")
        self.assertIn("4.5 GB", text)
        if job.work:
            job.work.release()

    def test_done_job_segment_compaction_and_auto_done_trimming(self):
        from vodlib import playlist as pl

        self.settings.by_channel = False
        self.publish("1", count=3)
        job = self.manager.add("twitch.tv/videos/1", auto=True, video_id="1")
        self.wait(job, J.DONE)
        self.assertIsNotNone(job.report)
        self.assertIn("共 3 片", job.message)
        for seg in job.segments:
            self.assertEqual(seg.url, "")
            self.assertEqual(seg.init_url, "")
            self.assertEqual(seg.candidates, [(seg.kind, "")])
            self.assertEqual(seg.choice, 0)

        # 確認 muted (choice > 0) 壓縮後仍保留 kind 且不發生 IndexError
        muted_job = J.Job(name="muted_compact")
        muted_seg = pl.Segment(
            index=0, start=0, duration=2.0, url="https://example.com/0.ts?token=abc",
            mark="muted",
            candidates=[("plain", "https://example.com/0.ts"), ("unmuted", "https://example.com/0-u.ts"),
                        ("muted", "https://example.com/0-m.ts")],
            init_url="https://example.com/init.mp4",
            choice=2, state="done", size=100, file="seg_000000.ts",
        )
        muted_job.playlist = pl.Playlist("https://example.com/a.m3u8", [muted_seg], ended=True)
        J.Manager._compact_done_job(muted_job)
        self.assertEqual(muted_seg.kind, "muted")
        self.assertEqual(muted_seg.candidates, [("muted", "")])
        self.assertEqual(muted_seg.choice, 0)
        self.assertEqual(muted_seg.url, "")
        self.assertEqual(muted_seg.init_url, "")

        # 自動完成任務數量上限裁剪 (保留最新 N 筆與手動/進行中任務)
        self.manager.MAX_DONE_AUTO_JOBS = 3
        self.manager.jobs.clear()
        manual_done = J.Job(name="manual_done", auto=False)
        manual_done.state = J.DONE
        auto_running = J.Job(name="auto_running", auto=True)
        auto_running.state = J.RUNNING
        auto_dones = []
        for idx in range(5):
            aj = J.Job(name=f"auto_{idx}", auto=True)
            aj.state = J.DONE
            auto_dones.append(aj)
        self.manager.jobs = [manual_done, auto_dones[0], auto_dones[1], auto_running, auto_dones[2], auto_dones[3], auto_dones[4]]
        self.manager._trim_done_auto_jobs()
        self.assertEqual([j.name for j in self.manager.jobs],
                         ["manual_done", "auto_running", "auto_2", "auto_3", "auto_4"])


if __name__ == "__main__":
    unittest.main()
