"""模擬 Twitch CDN 的 HTTP 伺服器與測試影片。"""
import functools
import gzip
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from vodlib.package import find_ffmpeg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FFMPEG = find_ffmpeg([os.environ.get("FFMPEG_DIR"), ROOT])


class Route:
    """status: 狀態碼 / fail: 前 N 次回 503 / truncate: 第一次送一半就斷線 / slow: 整片耗費秒數
    hang: 不回應 / no_range: 帶 Range 就回 405 / gzip_body: 要求壓縮時改給的內容"""

    def __init__(self, body=b"x" * 200, status=200, fail=0, truncate=False, slow=0, hang=False, no_range=False, gzip_body=None):
        self.body = body.encode() if isinstance(body, str) else body
        self.status, self.fail, self.truncate, self.slow = status, fail, truncate, slow
        self.hang, self.no_range, self.gzip_body = hang, no_range, gzip_body


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def _reply(self, status, body=b"", **headers):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self._reply(200, self.server.mock.gql(body))

    def do_GET(self):
        mock = self.server.mock
        mock.hits.append((self.path, self.headers.get("Range"), self.headers.get("Accept-Encoding")))
        route = mock.routes.get(self.path)
        ranged = self.headers.get("Range")
        if route is None:
            return self._reply(404)
        if route.hang:
            mock.closing.wait(10)
            self.close_connection = True
            return None
        if route.fail > 0:
            route.fail -= 1
            return self._reply(503)
        if route.no_range and ranged:
            return self._reply(405)
        if route.status != 200:
            return self._reply(route.status)
        if route.gzip_body and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            return self._reply(200, gzip.compress(route.gzip_body.encode()), Content_Encoding="gzip")
        if ranged:
            return self._reply(206, route.body[:1], Content_Range=f"bytes 0-0/{len(route.body)}")
        if not route.truncate and not route.slow:
            return self._reply(200, route.body)
        self.send_response(200)
        self.send_header("Content-Length", str(len(route.body)))
        self.end_headers()
        if route.truncate:
            route.truncate = False
            self.wfile.write(route.body[:len(route.body) // 2])
            self.close_connection = True
            return None
        step = max(1, len(route.body) // 50)
        for start in range(0, len(route.body), step):
            self.wfile.write(route.body[start:start + step])
            time.sleep(route.slow / 50)
        return None


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, *_):
        pass                    # 測試會故意斷線


class MockServer:
    def __init__(self):
        self.routes, self.hits = {}, []
        self.gql = lambda body: b'{"data":null}'
        self.closing = threading.Event()
        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.server.mock = self
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def add(self, *paths, **options):
        for path in paths:
            self.routes[path] = Route(**options)

    def count(self, path):
        return sum(hit[0] == path for hit in self.hits)

    def close(self):
        self.closing.set()
        self.server.shutdown()
        self.server.server_close()


def m3u8(*names, live=False, seconds=10, init=""):
    lines = ["#EXTM3U", f"#EXT-X-TARGETDURATION:{seconds}"] + ([f'#EXT-X-MAP:URI="{init}"'] if init else [])
    for name in names:
        lines += [f"#EXTINF:{seconds}.000,", name]
    return "\n".join(lines + ([] if live else ["#EXT-X-ENDLIST"])) + "\n"


def _ffmpeg(*arguments, cwd=None):
    result = subprocess.run([FFMPEG, "-y", "-nostdin", "-hide_banner", *arguments], cwd=cwd, capture_output=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    return result.stderr.decode("utf-8", "replace")


@functools.cache
def media():
    """產生測試片段: v*.ts 有聲、m*.ts 靜音 (各 10 片 2 秒)、f*.mp4 為 fMP4。"""
    folder = tempfile.mkdtemp(prefix="vodtest_media_")
    import atexit
    atexit.register(shutil.rmtree, folder, True)
    video = ["-f", "lavfi", "-i", "testsrc=size=320x180:rate=30"]
    codec = ["-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-c:a", "aac"]
    tone, silence = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"], ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"]
    for name, audio in (("v", tone), ("m", silence)):
        _ffmpeg(*video, *audio, "-t", "20", *codec, "-f", "segment", "-segment_time", "2", "-segment_format", "mpegts",
                f"{name}%d.ts", cwd=folder)
    _ffmpeg(*video, *tone, "-t", "6", *codec, "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod", "-hls_segment_type",
            "fmp4", "-hls_fmp4_init_filename", "init-0.mp4", "-hls_segment_filename", "f%d.mp4", "f.m3u8", cwd=folder)
    files = {}
    for name in os.listdir(folder):
        with open(os.path.join(folder, name), "rb") as source:
            files[name] = source.read()
    return files


def duration(path):
    match = re.search(r"Duration: (\d+):(\d+):([\d.]+)", _ffmpeg("-i", path))
    return int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3]) if match else -1


def volume(path, at):
    """指定時間點 1 秒內的平均音量 (dB)。靜音約為 -91。"""
    match = re.search(r"mean_volume: (-?[\d.]+)", _ffmpeg("-ss", str(at), "-t", "1", "-i", path, "-vn", "-af", "volumedetect", "-f", "null", "NUL"))
    return float(match[1]) if match else None


def wait_for(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False
