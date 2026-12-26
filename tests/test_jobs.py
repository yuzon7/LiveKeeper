import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from tests.mock import FFMPEG, MockServer, Route, duration, m3u8, media, wait_for
from vodlib import files, jobs as J
from vodlib.net import Client
from vodlib.twitch import ArchivedVideo, Channel, RestrictedVodError, Twitch, TwitchError, VideoInfo


class FakeGame:
    playing = False


class FakeTwitch(Twitch):
    def __init__(self, base):
        super().__init__(Client(timeout=3), gql_url=base + "/gql")
        self.base, self.found = base, []

    def video(self, video_id):
        if video_id == "404":
            raise TwitchError("找不到這支影片")
        if video_id == "999999999":
            raise RestrictedVodError("此 VOD 為訂閱者限定或無觀看權限 (999999999)")
        return f"{self.base}/{video_id}/a.m3u8", VideoInfo("標題 " + video_id, "頻道", "chan", datetime(2026, 12, 25, 12, tzinfo=timezone.utc))

    def live(self, login):
        channel = next((c for c in self.found if c.login == login), None)
        recording = next((v for v in (channel.videos if channel else []) if v.recording), None)
        if recording and recording.id != "restricted":
            return self.video(recording.id)
        info = VideoInfo("即時直播 " + login, login, login, datetime(2026, 12, 25, 12, tzinfo=timezone.utc), recording=True)
        info.sub_only_vod = bool(recording and recording.id == "restricted")
        return f"{self.base}/live_{login}/a.m3u8", info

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

    def make_manager(self):
        manager = J.Manager(self.settings, FFMPEG, FakeTwitch(self.mock.base), FakeGame(), temp_root=self.temp)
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
        self.assertTrue(any("無 VOD" in title and "無法回抓" in text for title, text, _ in self.manager.events))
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


if __name__ == "__main__":
    unittest.main()
