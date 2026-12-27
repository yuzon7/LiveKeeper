import threading
import unittest

from tests.mock import MockServer, Route, m3u8
from vodlib import playlist as pl
from vodlib.net import Client, HttpStatusError
from vodlib.twitch import Twitch, VideoInfo, identify


class PlaylistTest(unittest.TestCase):
    def setUp(self):
        self.mock, self.client = MockServer(), Client(timeout=3)
        self.addCleanup(self.mock.close)
        self.addCleanup(self.client.close)

    def probed(self, path):
        playlist = pl.fetch(self.client, self.mock.base + path)
        pl.probe_all(self.client, playlist.segments, threading.Event(), backoff=0.02)
        return playlist

    def names(self, playlist):
        return [s.candidates[s.choice][1].rsplit("/", 1)[-1] for s in playlist.segments]

    def test_plain_name_preferred_over_muted(self):
        self.mock.add("/v/a.m3u8", body=m3u8("122.ts", "123-muted.ts", "124-unmuted.ts"))
        self.mock.add("/v/122.ts", "/v/123.ts", "/v/123-muted.ts", "/v/124-unmuted.ts", "/v/124-muted.ts")
        playlist = self.probed("/v/a.m3u8")
        report = pl.make_report(playlist.segments)
        self.assertEqual(self.names(playlist), ["122.ts", "123.ts", "124-unmuted.ts"])
        self.assertEqual(self.mock.count("/v/122.ts"), 1, "一般片段只花一個請求")
        self.assertEqual((report.marked, report.recovered, report.percent, report.bytes), (2, 2, 100.0, 600))

    def test_falls_back_to_muted_only_after_403(self):
        self.mock.add("/v/a.m3u8", body=m3u8("122.ts", "123-unmuted.ts", "124-muted.ts", "125.ts"))
        self.mock.add("/v/122.ts", "/v/123-muted.ts", "/v/124-muted.ts", "/v/125-muted.ts")
        self.mock.add("/v/123.ts", "/v/123-unmuted.ts", "/v/125.ts", status=403)
        playlist = self.probed("/v/a.m3u8")
        report = pl.make_report(playlist.segments)
        self.assertEqual(self.names(playlist), ["122.ts", "123-muted.ts", "124-muted.ts", "125-muted.ts"])
        self.assertEqual((report.recovered, len(report.locked)), (0, 3))
        self.assertEqual(pl.time_ranges(report.locked), [(10.0, 40.0)])

    def test_server_errors_are_not_treated_as_muted(self):
        self.mock.add("/v/a.m3u8", body=m3u8("1-muted.ts", "2-muted.ts", "3.ts", "4.ts"))
        self.mock.add("/v/1-muted.ts", "/v/2-muted.ts")
        self.mock.add("/v/1.ts", fail=2)
        self.mock.add("/v/2.ts", fail=99)
        self.mock.add("/v/3.ts", no_range=True)
        playlist = self.probed("/v/a.m3u8")
        self.assertEqual([s.state for s in playlist.segments], ["ready", "unknown", "ready", "missing"])
        self.assertEqual(self.names(playlist)[:2], ["1.ts", "2.ts"])

    def test_two_encodings_and_master(self):
        self.mock.routes["/v/a.m3u8"] = Route(m3u8("1-muted.ts", "2-muted.ts"), gzip_body=m3u8("1.ts", "2-muted.ts"))
        playlist = pl.fetch(self.client, self.mock.base + "/v/a.m3u8")
        self.assertEqual([s.mark for s in playlist.segments], ["", "muted"])
        self.assertEqual([hit[2] for hit in self.mock.hits], ["deflate, gzip", ""])
        self.mock.add("/m.m3u8", body="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=9000000,RESOLUTION=1280x720\nlow/i.m3u8\n"
                      '#EXT-X-STREAM-INF:BANDWIDTH=6000000,CODECS="a,b",RESOLUTION=1920x1080,FRAME-RATE=60.0\nhigh/i.m3u8\n')
        self.mock.add("/high/i.m3u8", body=m3u8("7.ts", live=True))
        playlist = pl.fetch(self.client, self.mock.base + "/m.m3u8")
        self.assertTrue(playlist.segments[0].url.endswith("/high/7.ts"))
        self.assertFalse(playlist.ended)

    def test_parses_target_duration_and_media_sequence(self):
        playlist = pl.parse("#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:42\n#EXTINF:2.0,\na.ts\n",
                            "https://example.com/live.m3u8")
        self.assertEqual(playlist.target_duration, 2.0)
        self.assertEqual(playlist.media_sequence, 42)

    def test_skips_twitch_stitched_ads(self):
        body = "\n".join([
            "#EXTM3U",
            "#EXT-X-TARGETDURATION:2",
            "#EXT-X-MEDIA-SEQUENCE:100",
            "#EXTINF:2.0,live",
            "seg0.ts",
            '#EXT-X-DATERANGE:ID="stitched-ad-1",CLASS="twitch-stitched-ad",START-DATE="2026-01-01T00:00:00Z",DURATION=4.0',
            "#EXT-X-DISCONTINUITY",
            "#EXTINF:2.0,live",
            "ad_daterange_1.ts",
            "#EXTINF:2.0,live",
            "ad_daterange_2.ts",
            "#EXT-X-DISCONTINUITY",
            "#EXTINF:2.0,live",
            "seg1.ts",
            "#EXTINF:2.0,Amazon|999",
            "ad_title_amazon.ts",
            "#EXTINF:2.0,twitch-stitched-ad",
            "ad_title_twitch.ts",
            "#EXTINF:2.0,Stitched-Ad",
            "ad_title_stitched.ts",
            "#EXTINF:2.0,live",
            "seg2.ts",
            '#EXT-X-DATERANGE:ID="scte-1",SCTE35-OUT=0xFC30',
            "#EXTINF:2.0,live",
            "ad_scte_dr.ts",
            '#EXT-X-DATERANGE:ID="stream-1",CLASS="twitch-stream-source"',
            "#EXTINF:2.0,live",
            "seg3.ts",
            "#EXT-X-SCTE35-OUT:DURATION=4.0",
            "#EXT-X-DISCONTINUITY",
            "#EXTINF:2.0,live",
            "ad_scte_block_1.ts",
            "#EXT-X-DISCONTINUITY",
            "#EXTINF:2.0,live",
            "ad_scte_block_2.ts",
            "#EXT-X-SCTE35-IN",
            "#EXTINF:2.0,live",
            "seg4.ts",
            "#EXTINF:2.0,live",
            "https://cdn.example.com/stitched-ad/ad_path.ts",
            "#EXTINF:2.0,live",
            "https://aax.amazon-adsystem.com/e/ad_host.ts",
            "#EXTINF:2.0,live",
            "https://cdn.example.com/amazon-adsystem/ad_path2.ts",
            "#EXTINF:3.0,live",
            "seg5.ts",
        ])
        playlist = pl.parse(body, "https://example.com/live/index.m3u8")
        self.assertEqual([s.url.rsplit("/", 1)[-1] for s in playlist.segments],
                         ["seg0.ts", "seg1.ts", "seg2.ts", "seg3.ts", "seg4.ts", "seg5.ts"])
        self.assertEqual([s.index for s in playlist.segments], [0, 1, 2, 3, 4, 5])
        self.assertEqual([s.start for s in playlist.segments], [0.0, 2.0, 4.0, 6.0, 8.0, 10.0])
        self.assertEqual(playlist.seconds, 13.0)

    def test_clear_errors(self):
        self.mock.add("/page", body="<html></html>")
        with self.assertRaisesRegex(pl.PlaylistError, "不是 M3U8"):
            pl.fetch(self.client, self.mock.base + "/page")
        with self.assertRaisesRegex(HttpStatusError, "404"):
            pl.fetch(self.client, self.mock.base + "/none.m3u8")

    def test_query_token_and_relative_urls(self):
        base = self.mock.base
        playlist = pl.parse(m3u8("sub/5-muted.ts?x=1-muted.ts", base + "/abs/6.ts", "/root/7-unmuted.ts"), base + "/v/a.m3u8?token=a%2Fb")
        self.assertEqual([s.candidates[0][1] for s in playlist.segments],
                         [base + "/v/sub/5.ts?x=1-muted.ts", base + "/abs/6.ts", base + "/root/7.ts"])
        query = "?token=a%2Fb%26c&sig=x'(1)"
        self.mock.add("/v/a.m3u8" + query, body=m3u8("1.ts", "2-muted.ts"))
        self.mock.add(*(f"/v/{n}.ts{query}" for n in ("1", "2", "2-muted")))
        playlist = pl.fetch(self.client, base + "/v/a.m3u8" + query)
        self.assertTrue(pl.inherit_query_if_needed(self.client, playlist), "分片需要 token 時自動帶上")
        pl.probe_all(self.client, playlist.segments, threading.Event())
        self.assertEqual([s.state for s in playlist.segments], ["ready", "ready"])
        self.mock.add("/v/1.ts", "/v/2.ts")
        playlist = pl.fetch(self.client, base + "/v/a.m3u8" + query)
        self.assertFalse(pl.inherit_query_if_needed(self.client, playlist), "不需要時不附加")


class TwitchTest(unittest.TestCase):
    def test_identify(self):
        cases = {
            "https://www.twitch.tv/videos/123456?t=1h": ("video", "123456"),
            "twitch.tv/xQc": ("channel", "xqc"), "https://m.twitch.tv/some_one/videos": ("channel", "some_one"),
            "https://x.cloudfront.net/a/chunked/index-dvr.m3u8?token=1&b='(": ("m3u8", "https://x.cloudfront.net/a/chunked/index-dvr.m3u8?token=1&b='("),
            "https://www.twitch.tv/directory": None, "not a url & calc": None, "file:///c:/x.m3u8": None}
        for text, expected in cases.items():
            self.assertEqual(identify(text), expected, text)

    def test_title_from_m3u8(self):
        mock = MockServer()
        self.addCleanup(mock.close)
        folder = "abc123_some_name_999_1797973591"
        mock.gql = lambda body: ('{"data":{"user":{"videos":{"edges":[{"node":{"id":"1","title":"標題: A/B?","status":"RECORDED",'
                                 '"createdAt":"2026-12-22T12:00:00Z","owner":{"displayName":"某人","login":"some_name"},'
                                 '"seekPreviewsURL":"https://x/%s/storyboards/1-info.json"}}]}}}}' % folder).encode()
        twitch = Twitch(Client(), gql_url=mock.base + "/gql")
        info = twitch.describe(f"https://x.net/{folder}/chunked/index-dvr.m3u8")
        self.assertEqual(info.file_name, "2026-12-22 某人 - 標題: A/B?")
        mock.gql = lambda body: b"broken"
        self.assertEqual(twitch.describe(f"https://x.net/{folder}/chunked/index-dvr.m3u8").channel, "some_name", "查詢失敗時退回網址資訊")
        self.assertEqual(twitch.describe("https://x.net/other.m3u8"), VideoInfo())

    def test_auth_token_header_and_whoami(self):
        import json as _json
        import os as _os
        import tempfile as _tempfile
        from vodlib import jobs as _J
        from vodlib.net import HttpStatusError
        from vodlib.twitch import TwitchError

        seen = []

        class StubClient:
            def __init__(self, status=200, payload=b'{"data":{"currentUser":{"login":"me","displayName":"Me"}}}'):
                self.status, self.payload = status, payload

            def get(self, url, headers=None, body=None):
                seen.append(dict(headers or {}))
                if self.status >= 400:
                    raise HttpStatusError(self.status)
                return self.payload, url

        t = Twitch(StubClient(), auth_token="  OAuth abc123  ")
        self.assertEqual(t._token(), "abc123")
        self.assertEqual(t.whoami(), ("me", "Me"))
        self.assertEqual(seen[-1].get("Authorization"), "OAuth abc123")

        empty = Twitch(StubClient(), auth_token="   ")
        self.assertIsNone(empty.whoami())
        empty._query("query{x}")
        self.assertNotIn("Authorization", seen[-1])

        bad = Twitch(StubClient(status=401), auth_token="expired")
        with self.assertRaises(TwitchError) as ctx:
            bad._query("query{x}")
        self.assertIn("auth-token", str(ctx.exception))

        # Verify Settings encrypts auth_token with DPAPI and auto-migrates legacy plaintext (including .bak)
        with _tempfile.TemporaryDirectory() as tmp:
            path = _os.path.join(tmp, "settings.json")
            s = _J.Settings.load(path)
            s.auth_token = "tok_xyz"
            s.save()
            with open(path, encoding="utf-8") as f:
                saved = _json.load(f)
            self.assertTrue(saved["auth_token"].startswith("dpapi:"))
            self.assertNotIn("tok_xyz", saved["auth_token"])
            loaded = _J.Settings.load(path)
            self.assertEqual(loaded.auth_token, "tok_xyz")

            # Legacy plaintext settings.json & .bak auto-upgrade on load
            legacy_path = _os.path.join(tmp, "legacy.json")
            with open(legacy_path, "w", encoding="utf-8") as f:
                _json.dump({"auth_token": "plain_old_tok"}, f)
            with open(legacy_path + ".bak", "w", encoding="utf-8") as f:
                _json.dump({"auth_token": "plain_bak_tok"}, f)
            migrated = _J.Settings.load(legacy_path)
            self.assertEqual(migrated.auth_token, "plain_old_tok")
            with open(legacy_path, encoding="utf-8") as f:
                self.assertTrue(_json.load(f)["auth_token"].startswith("dpapi:"))
            with open(legacy_path + ".bak", encoding="utf-8") as f:
                self.assertTrue(_json.load(f)["auth_token"].startswith("dpapi:"))


if __name__ == "__main__":
    unittest.main()
