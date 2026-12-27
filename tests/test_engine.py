import os
import shutil
import tempfile
import threading
import time
import unittest

from tests.mock import FFMPEG, MockServer, Route, duration, m3u8, media, volume, wait_for
from vodlib import files, package, playlist as pl, system
from vodlib.engine import DiskError, Downloader, LiveFeed
from vodlib.net import Client


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.mock, self.client = MockServer(), Client(timeout=3)
        self.addCleanup(self.mock.close)
        self.addCleanup(self.client.close)
        self.root = tempfile.mkdtemp(prefix="vod 測試 & (100%) '")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.work = files.WorkFolder.create(self.root, "x")
        self.addCleanup(self.work.release)

    def probed(self, *names, **options):
        self.mock.add("/v/a.m3u8", body=m3u8(*names, **options))
        playlist = pl.fetch(self.client, self.mock.base + "/v/a.m3u8")
        pl.probe_all(self.client, playlist.segments, threading.Event(), backoff=0.02)
        return playlist

    def engine(self, playlist, **options):
        return Downloader(self.client, playlist.segments, self.work.path, **{"backoff": 0.02, "attempts": 4, **options})

    def test_retry_fallback_and_resume(self):
        self.mock.add(*(f"/v/{n}.ts" for n in (1, 2, 3, 4)))
        self.mock.add("/v/2-muted.ts", body=b"m" * 50)
        playlist = self.probed("1.ts", "2.ts", "3.ts", "4.ts")
        routes = self.mock.routes           # 探測通過之後，伺服器狀態才改變
        routes["/v/1.ts"].fail, routes["/v/2.ts"].status = 2, 403
        routes["/v/3.ts"].truncate, routes["/v/4.ts"].fail = True, 99
        engine = self.engine(playlist)
        self.assertEqual(engine.run(), "completed")
        self.assertEqual([s.state for s in playlist.segments], ["done", "done", "done", "failed"])
        self.assertEqual((playlist.segments[1].kind, playlist.segments[1].downgraded), ("muted", True), "途中變 403 立即退回")
        self.assertEqual(os.path.getsize(os.path.join(self.work.path, playlist.segments[2].file)), 200, "斷線的片段已補齊")
        self.assertFalse([f for f in os.listdir(self.work.path) if f.endswith(".part")])
        routes["/v/4.ts"].fail, before = 0, self.mock.count("/v/1.ts")
        playlist.segments[3].state = "unknown"
        engine.run()
        self.assertEqual((playlist.segments[3].state, self.mock.count("/v/1.ts")), ("done", before), "只補缺片")

    def test_expired_and_hanging(self):
        names = [f"{n}.ts" for n in range(12)]
        self.mock.add(*("/v/" + n for n in names))
        playlist = self.probed(*names)
        for name in names:
            self.mock.routes["/v/" + name].status = 403
        self.assertEqual(self.engine(playlist, workers=4, max_lost=5).run(), "expired")
        self.mock.add("/v/h.ts")
        playlist = self.probed("h.ts")
        self.mock.routes["/v/h.ts"].hang = True
        self.client.timeout = 0.5
        started = time.monotonic()
        Downloader(Client(timeout=0.5), playlist.segments, self.work.path, attempts=2, backoff=0.02).run()
        self.assertEqual(playlist.segments[0].state, "failed")
        self.assertLess(time.monotonic() - started, 4)

    def test_disk_error_stops(self):
        self.mock.add("/v/1.ts")
        playlist = self.probed("1.ts")
        engine = Downloader(self.client, playlist.segments, os.path.join(self.root, "missing"))
        self.assertEqual(engine.run(), "disk")
        full = OSError(28, "No space left")
        self.assertIsInstance(engine._disk_error(full), DiskError)
        self.assertIn("空間不足", str(engine._disk_error(full)))

    def test_full_flow_audio(self):
        data = media()
        names = [f"{n}-muted.ts" if n in (3, 4) else f"{n}-unmuted.ts" if n == 7 else f"{n}.ts" for n in range(10)]
        for n in range(10):
            if n != 4:
                self.mock.add(f"/v/{n}.ts", body=data[f"v{n}.ts"])
        self.mock.add("/v/3-muted.ts", body=data["m3.ts"])
        self.mock.add("/v/4-muted.ts", body=data["m4.ts"])
        playlist = self.probed(*names, seconds=2)
        self.assertEqual(self.engine(playlist).run(), "completed")
        output = files.unique_path(self.root, files.safe_name("精華 & 100% 'x' (1) 😀"))
        package.package(FFMPEG, playlist.segments, self.work.path, output, background=True)
        self.assertAlmostEqual(duration(output), 20, delta=0.3)
        self.assertGreater(volume(output, 6.3), -40, "找回的片段有聲音")
        self.assertLess(volume(output, 8.3), -60, "鎖死的片段為靜音且未中斷")
        self.assertGreater(volume(output, 14.3), -40)
        with self.assertRaises(package.PackageError):
            package.package(FFMPEG, playlist.segments, tempfile.gettempdir(), os.path.join(self.root, "bad.mp4"))
        with self.assertRaisesRegex(package.PackageError, "中斷"):
            package.package(FFMPEG, playlist.segments, self.work.path, os.path.join(self.root, "bad.mp4"), stopped=lambda: True)
        self.assertFalse(os.path.exists(os.path.join(self.root, "bad.mp4")), "失敗或中斷時不留半成品")

    def test_abort_is_immediate_and_mergeable(self):
        data = media()
        for n in range(10):
            self.mock.routes[f"/v/{n}.ts"] = Route(data[f"v{n}.ts"], slow=0 if n < 4 else 10)
        playlist = self.probed(*(f"{n}.ts" for n in range(10)), seconds=2)
        started = time.monotonic()
        reason = self.engine(playlist, workers=5).run(should_abort=lambda: time.monotonic() - started > 1)
        self.assertEqual(reason, "aborted")
        self.assertLess(time.monotonic() - started, 1.6)
        self.assertFalse([f for f in os.listdir(self.work.path) if f.endswith(".part")])
        output = os.path.join(self.root, "part.mp4")
        package.package(FFMPEG, playlist.segments, self.work.path, output)
        self.assertAlmostEqual(duration(output), 8, delta=0.3)
        self.assertTrue(self.work.remove())

    def test_live_recording_until_end(self):
        data = media()
        for n in range(10):
            self.mock.add(f"/v/{n}.ts", body=data[f"v{n}.ts"])
        playlist = self.probed("0.ts", "1.ts", live=True, seconds=2)

        def broadcast():
            for count in (4, 6):
                time.sleep(0.4)
                self.mock.add("/v/a.m3u8", body=m3u8(*(f"{n}.ts" for n in range(count)), live=True, seconds=2))
            self.mock.routes["/v/a.m3u8"].status = 503            # 短暫故障不應被當成關台
            time.sleep(0.4)
            self.mock.add("/v/a.m3u8", body=m3u8(*(f"{n}{'-unmuted' if n < 3 else ''}.ts" for n in range(8)), seconds=2))

        threading.Thread(target=broadcast, daemon=True).start()
        feed = LiveFeed(self.client, playlist, interval=0.1)
        self.assertEqual(self.engine(playlist, feed=feed, background=True).run(), "completed")
        self.assertEqual([s.index for s in playlist.segments], list(range(8)), "關台後的消音標記不會造成重複")
        self.assertTrue(all(s.state == "done" for s in playlist.segments))
        output = os.path.join(self.root, "live.mp4")
        package.package(FFMPEG, playlist.segments, self.work.path, output)
        self.assertAlmostEqual(duration(output), 16, delta=0.3)

    def test_fmp4(self):
        data = media()
        for name in ("init-0.mp4", "f0.mp4", "f1.mp4", "f2.mp4"):
            self.mock.add("/v/" + name, body=data[name])
        self.mock.add("/v/a.m3u8", body=data["f.m3u8"])
        playlist = pl.fetch(self.client, self.mock.base + "/v/a.m3u8")
        init = package.save_init_files(self.client, playlist.segments, self.work.path)
        self.engine(playlist).run()
        output = os.path.join(self.root, "f.mp4")
        package.package(FFMPEG, playlist.segments, self.work.path, output, init)
        self.assertAlmostEqual(duration(output), 6, delta=0.3)

    def test_live_feed_refreshes_on_403_and_marks_expired(self):
        self.mock.add("/v/old.m3u8", status=403)
        self.mock.add("/v/new.m3u8", body=m3u8("0.ts", "1.ts", seconds=2))
        playlist = pl.Playlist(self.mock.base + "/v/old.m3u8", [
            pl.Segment(index=0, start=0, duration=2, url=self.mock.base + "/v/0.ts",
                       mark="", candidates=[("plain", self.mock.base + "/v/0.ts")])
        ], ended=False)
        calls = []

        def refresh_ok():
            calls.append("refresh")
            return self.mock.base + "/v/new.m3u8"

        feed = LiveFeed(self.client, playlist, interval=0.05, refresh=refresh_ok)
        updates = list(feed.updates(threading.Event()))
        self.assertEqual(calls, ["refresh"])
        self.assertTrue(feed.ended)
        self.assertFalse(feed.expired)
        self.assertEqual(len(updates), 1)
        self.assertEqual([s.index for s in updates[0]], [1])

        # Persistent 403 when refresh returns None must mark expired=True, NOT ended=True
        playlist2 = pl.Playlist(self.mock.base + "/v/old.m3u8", [
            pl.Segment(index=0, start=0, duration=2, url=self.mock.base + "/v/0.ts",
                       mark="", candidates=[("plain", self.mock.base + "/v/0.ts")])
        ], ended=False)
        feed2 = LiveFeed(self.client, playlist2, interval=0.01, refresh=lambda: None)
        list(feed2.updates(threading.Event()))
        self.assertTrue(feed2.expired)
        self.assertFalse(feed2.ended)

    def test_package_rejects_truncated_output(self):
        from unittest import mock as _mock
        data = media()
        self.mock.add("/v/0.ts", body=data["v0.ts"])
        playlist = self.probed("0.ts", seconds=2)
        self.engine(playlist).run()
        playlist.segments[0].duration = 120.0
        output = os.path.join(self.root, "trunc.mp4")
        # 模擬 ffmpeg 回報長度遠短於預期且回傳 0
        with self.assertRaisesRegex(package.PackageError, "長度異常"):
            package.package(FFMPEG, playlist.segments, self.work.path, output)
        self.assertFalse(os.path.exists(output), "異常成品應被移除，暫存檔必須保留")

    def test_game_limit(self):
        self.mock.add("/v/1.ts", body=b"x" * 3_000_000)
        playlist = self.probed("1.ts")
        started = time.monotonic()
        self.engine(playlist, limiter=system.RateLimiter(lambda: 2_000_000)).run()
        self.assertGreater(time.monotonic() - started, 1.2, "限速 2 MB/s 時 3 MB 至少要 1.2 秒")
        limit = [200_000]
        self.mock.add("/v/2.ts", body=b"x" * 3_000_000)
        playlist = self.probed("2.ts")
        threading.Timer(0.6, lambda: limit.__setitem__(0, 0)).start()
        started = time.monotonic()
        self.engine(playlist, limiter=system.RateLimiter(lambda: limit[0])).run()
        self.assertTrue(0.5 < time.monotonic() - started < 3, "中途關閉限速應立即恢復全速 (原本要 15 秒)")
        playing = [True]
        monitor = system.GameMonitor(detect=lambda: playing[0], cooldown=0.3)
        self.assertTrue(monitor.playing)
        playing[0], monitor._checked = False, 0.0
        self.assertTrue(monitor.playing, "剛離開全螢幕仍視為遊戲中")
        self.assertTrue(wait_for(lambda: not monitor.playing, 3))


class FilesTest(unittest.TestCase):
    def test_names(self):
        name = "中文 & 100% 'it''s' (1) $(calc) `x 😀"
        self.assertEqual(files.safe_name(name + ".mp4"), name)
        self.assertEqual(files.safe_name("a/b\\c:d?\n"), "a_b_c_d_")
        self.assertEqual(files.safe_name("..\\..\\evil"), ".._.._evil")
        self.assertEqual(files.safe_name("CON"), "_CON")
        self.assertTrue(files.safe_name(" ").startswith("twitch_vod_"))

    def test_unique_and_leftovers(self):
        with tempfile.TemporaryDirectory() as root:
            open(os.path.join(root, "a.mp4"), "w").close()
            self.assertTrue(files.unique_path(root, "a").endswith("a_1.mp4"))
            active, stale = files.WorkFolder.create(root, "使用中"), files.WorkFolder.create(root, "殘留 & 標題")
            stale.release()
            os.mkdir(os.path.join(root, files.TEMP_PREFIX + "foreign"))
            found = files.find_leftovers([root])
            self.assertEqual([f.name for f in found], ["殘留 & 標題"], "不列出使用中與非本程式的資料夾")
            self.assertEqual(found[0].folder_name, "")
            found[0]._info = {"name": "2026-12-24 羅傑 - 標題 - 副標"}.get
            self.assertEqual(found[0].folder_name, "羅傑", "舊版暫存由檔名判斷實況主")
            self.assertTrue(found[0].remove() and active.remove())

    def test_segment_validation_and_legacy_migration(self):
        data = media()
        with tempfile.TemporaryDirectory() as root:
            good_ts = os.path.join(root, "seg_000000.ts")
            nul_ts = os.path.join(root, "seg_000001.ts")
            short_ts = os.path.join(root, "seg_000002.ts")
            good_mp4 = os.path.join(root, "init_0.mp4")
            nul_mp4 = os.path.join(root, "seg_000003.mp4")
            with open(good_ts, "wb") as f:
                f.write(data["v0.ts"])
            with open(nul_ts, "wb") as f:
                f.write(b"\x00" * 4096)
            with open(short_ts, "wb") as f:
                f.write(b"\x47" * 100)
            with open(good_mp4, "wb") as f:
                f.write(data["init-0.mp4"])
            with open(nul_mp4, "wb") as f:
                f.write(b"\x00" * 2048)

            self.assertTrue(files.is_valid_segment(good_ts))
            self.assertFalse(files.is_valid_segment(nul_ts))
            self.assertFalse(files.is_valid_segment(short_ts))
            self.assertTrue(files.is_valid_segment(good_mp4))
            self.assertFalse(files.is_valid_segment(nul_mp4))
            self.assertFalse(files.is_valid_segment(os.path.join(root, "missing.ts")))

            # Migration copies legacy settings.json and .bak only if destination does not exist
            legacy_dir = os.path.join(root, "legacy")
            data_dir = os.path.join(root, "appdata")
            os.mkdir(legacy_dir)
            with open(os.path.join(legacy_dir, "settings.json"), "w", encoding="utf-8") as f:
                f.write('{"save_dir": "D:/VOD"}')
            with open(os.path.join(legacy_dir, "settings.json.bak"), "w", encoding="utf-8") as f:
                f.write('{"save_dir": "E:/VOD"}')
            self.assertTrue(files.migrate_legacy_settings(legacy_dir, data_dir))
            self.assertTrue(os.path.isfile(os.path.join(data_dir, "settings.json")))
            self.assertTrue(os.path.isfile(os.path.join(data_dir, "settings.json.bak")))
            self.assertFalse(files.migrate_legacy_settings(legacy_dir, data_dir))

    def test_choose_temp_root_ssd_low_space_and_free_bytes(self):
        from collections import namedtuple
        from unittest import mock

        Usage = namedtuple("Usage", "total used free")
        gb = 1024 ** 3
        needed = 10 * gb  # threshold = needed + RESERVE_BYTES (30 GB)

        # Real drive returns int; OSError returns None
        self.assertIsInstance(files.free_bytes(tempfile.gettempdir()), int)
        with mock.patch("vodlib.files.shutil.disk_usage", side_effect=OSError("missing")):
            self.assertIsNone(files.free_bytes("Z:\\nonexistent"))

        save_dir = "D:\\VOD"
        roots = ["C:\\Temp\\TwitchVOD", "E:\\TwitchVOD_temp", "F:\\TwitchVOD_temp", save_dir]
        ssd_map = {"C": True, "D": True, "E": True, "F": False}

        def fake_is_ssd(path):
            return ssd_map.get(path[0].upper(), False)

        # Case 1: save_dir is SSD with low space -> picks SSD with most free space >= threshold (ignores HDD F:)
        usage_low = {
            "C:\\": Usage(500 * gb, 450 * gb, 50 * gb),
            "D:\\": Usage(500 * gb, 480 * gb, 20 * gb),   # < 30 GB
            "E:\\": Usage(1000 * gb, 800 * gb, 200 * gb), # SSD, largest >= 30 GB
            "F:\\": Usage(4000 * gb, 100 * gb, 3900 * gb),# HDD, should be ignored
        }
        with mock.patch("vodlib.files.is_ssd", side_effect=fake_is_ssd), \
             mock.patch("vodlib.files.temp_roots", return_value=roots), \
             mock.patch("vodlib.files.shutil.disk_usage", side_effect=lambda p: usage_low[p.upper()]):
            self.assertEqual(files.choose_temp_root(save_dir, needed), "E:\\TwitchVOD_temp")

        # Case 2: save_dir is SSD with enough space -> returns save_dir immediately
        usage_ok = dict(usage_low, **{"D:\\": Usage(500 * gb, 400 * gb, 100 * gb)})
        with mock.patch("vodlib.files.is_ssd", side_effect=fake_is_ssd), \
             mock.patch("vodlib.files.temp_roots", return_value=roots), \
             mock.patch("vodlib.files.shutil.disk_usage", side_effect=lambda p: usage_ok[p.upper()]):
            self.assertEqual(files.choose_temp_root(save_dir, needed), save_dir)

        # Case 3: save_dir is SSD with low space and NO other SSD has enough -> falls back to save_dir
        usage_all_low = {
            "C:\\": Usage(500 * gb, 490 * gb, 10 * gb),
            "D:\\": Usage(500 * gb, 480 * gb, 20 * gb),
            "E:\\": Usage(1000 * gb, 985 * gb, 15 * gb),
            "F:\\": Usage(4000 * gb, 100 * gb, 3900 * gb),
        }
        with mock.patch("vodlib.files.is_ssd", side_effect=fake_is_ssd), \
             mock.patch("vodlib.files.temp_roots", return_value=roots), \
             mock.patch("vodlib.files.shutil.disk_usage", side_effect=lambda p: usage_all_low[p.upper()]):
            self.assertEqual(files.choose_temp_root(save_dir, needed), save_dir)

        # Case 4: save_dir is SSD and disk_usage fails -> returns save_dir
        with mock.patch("vodlib.files.is_ssd", side_effect=fake_is_ssd), \
             mock.patch("vodlib.files.temp_roots", return_value=roots), \
             mock.patch("vodlib.files.shutil.disk_usage", side_effect=OSError("io error")):
            self.assertEqual(files.choose_temp_root(save_dir, needed), save_dir)


if __name__ == "__main__":
    unittest.main()
