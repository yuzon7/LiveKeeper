"""併發分片下載與直播持續錄製。"""
import errno
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import playlist as pl
from . import system
from .net import GONE, HttpStatusError, NetworkError


class DiskError(Exception):
    """寫入本機檔案失敗 (空間不足、磁碟移除等)，重試網路沒有意義。"""


@dataclass
class Stats:
    bytes: int = 0
    percent: float = 0.0
    speed: float = 0.0
    eta: float = -1.0
    done: int = 0
    total: int = 0
    seconds: float = 0.0       # 已完成片段的影片長度


class SpeedMeter:
    """最近 15 秒的平均速度，另以指數平滑提供穩定的 ETA。"""

    def __init__(self):
        self.samples = deque()
        self.smooth = 0.0

    def update(self, now, total):
        self.samples.append((now, total))
        while len(self.samples) > 2 and now - self.samples[0][0] > 15:
            self.samples.popleft()
        then, before = self.samples[0]
        speed = max(0.0, (total - before) / (now - then)) if now > then else 0.0
        self.smooth = speed if self.smooth <= 0 else 0.9 * self.smooth + 0.1 * speed
        return speed


class Downloader:
    """每片先寫 .part，長度核對無誤才改名，因此 seg_* 一定是完整檔。

    - 403/404/410: 立即換下一個候選 (最後才是消音版)；都沒有 -> lost
    - 逾時/斷線/5xx: 指數退避重試；用盡 -> failed
    已完成的片段會略過，所以失敗後重新 run() 就是續傳。
    """

    def __init__(self, client, segments, folder, workers=16, attempts=6, backoff=1.0,
                 network_down=120, max_lost=30, feed=None,
                 background=False, limiter=None):
        self.client, self.segments, self.folder = client, segments, folder
        self.workers, self.attempts, self.backoff = workers, attempts, backoff
        self.network_down, self.max_lost, self.feed = network_down, max_lost, feed
        self.background, self.limiter = background, limiter
        self.disk_message = ""

    def run(self, should_abort=None, on_progress=None):
        """回傳結束原因: completed / aborted / disk / network / expired"""
        self._stop = threading.Event()
        self._cond = threading.Condition()
        self._reason = None
        self._lost_streak = 0
        self._active = 0
        self._bytes = sum(s.size for s in self.segments if s.state == "done")
        self._queue = deque(s for s in self.segments if s.state not in ("done", "missing"))
        self._open = self.feed is not None
        threads = [threading.Thread(target=self._work, args=(self._stop,), daemon=True) for _ in range(self.workers)]
        if self.feed:
            threads.append(threading.Thread(target=self._follow, args=(self._stop,), daemon=True))
        for thread in threads:
            thread.start()

        meter, last_bytes, last_change, next_draw = SpeedMeter(), -1, time.monotonic(), 0.0
        try:
            while self._reason is None:
                now = time.monotonic()
                with self._cond:
                    idle = not self._queue and not self._active
                    if idle and not self._open:
                        self._reason = "completed"
                        break
                if should_abort and should_abort():
                    self._reason = "aborted"
                    break
                if self._bytes != last_bytes or idle:       # 直播等待新片段時不算斷線
                    last_bytes, last_change = self._bytes, now
                elif now - last_change > self.network_down:
                    self._reason = "network"
                    break
                if on_progress and now >= next_draw:
                    next_draw = now + (1.0 if self.background else 0.3)
                    on_progress(self._stats(meter, now))
                time.sleep(0.25 if self.background else 0.03)
        finally:
            self._stop.set()
            with self._cond:
                self._cond.notify_all()
            if self._reason != "completed":
                self.client.abort()
            deadline = time.monotonic() + 1.5       # 正在建立連線的執行緒不必等，它們醒來後會自行結束
            for thread in threads:
                thread.join(max(0.0, deadline - time.monotonic()))
        if on_progress and self._reason == "completed":
            on_progress(self._stats(meter, time.monotonic()))
        return self._reason

    def _stats(self, meter, now):
        with self._cond:
            segments = list(self.segments)
            done = [s for s in segments if s.state == "done"]
            count = sum(s.state != "missing" for s in segments)
            sizes = [s.size for s in segments if s.size]
            current = self._bytes
        total = sum(sizes) / len(sizes) * count if sizes else 0
        speed = meter.update(now, current)
        percent = 100 * current / total if total else 0
        return Stats(
            bytes=current, percent=100.0 if len(done) == count else min(99.9, percent), speed=speed,
            eta=max(0.0, total - current) / meter.smooth if meter.smooth > 1024 and total else -1.0,
            done=len(done), total=count, seconds=sum(s.duration for s in done))

    def _finish(self, reason):
        with self._cond:
            self._reason = self._reason or reason
            self._cond.notify_all()

    def _work(self, stop):
        if self.background:
            system.lower_thread_priority()
        while True:
            with self._cond:
                while not self._queue and not stop.is_set():
                    self._cond.wait()
                if stop.is_set():
                    return
                seg = self._queue.popleft()
                self._active += 1
            try:
                self._fetch(seg, stop)
            except DiskError as error:
                self.disk_message = str(error)
                self._finish("disk")
            finally:
                with self._cond:
                    self._active -= 1

    def _fetch(self, seg, stop):
        extension = os.path.splitext(urlsplit(seg.candidates[0][1]).path)[1].lower()
        name = f"seg_{seg.index:06d}{extension if extension in ('.ts', '.mp4', '.m4s') else '.ts'}"
        final = os.path.join(self.folder, name)
        attempt = 0
        while not stop.is_set():
            status, size = self._try_once(seg.candidates[seg.choice][1], final, stop)
            if status == 200:
                with self._cond:
                    seg.size, seg.file, seg.state = size, name, "done"
                    self._lost_streak = 0
                return
            if status in GONE:
                if seg.choice + 1 < len(seg.candidates):
                    with self._cond:
                        seg.choice += 1
                        seg.downgraded = seg.kind == "muted"
                    attempt = 0
                    continue
                with self._cond:
                    seg.state = "lost"
                    self._lost_streak += 1
                    streak = self._lost_streak
                if streak >= self.max_lost:
                    self._finish("expired")
                return
            attempt += 1
            if attempt >= self.attempts:
                with self._cond:
                    seg.state = "failed"
                return
            stop.wait(min(30, self.backoff * 2 ** (attempt - 1)))

    def _try_once(self, url, final, stop):
        """下載一次。回傳 (狀態碼, 大小)；連線問題以狀態碼 0 表示。"""
        part = final + ".part"
        received = 0

        def write(block):
            nonlocal received
            try:
                output.write(block)
            except OSError as error:
                raise self._disk_error(error) from error
            received += len(block)
            with self._cond:
                self._bytes += len(block)
            if self.limiter:
                self.limiter.wait(len(block), stop)

        status = 0
        try:
            try:
                output = open(part, "wb", buffering=256 * 1024)
            except OSError as error:
                raise self._disk_error(error) from error
            try:
                with output:
                    try:
                        status = self.client.download(url, write, stop.is_set)
                    except NetworkError:
                        status = 0
            except OSError as error:
                raise self._disk_error(error) from error
            if status == 200:
                try:
                    os.replace(part, final)
                except OSError as error:
                    raise self._disk_error(error) from error
                return 200, received
            return status, 0
        finally:
            if status != 200:
                with self._cond:
                    self._bytes -= received
                try:
                    os.remove(part)
                except OSError:
                    pass

    @staticmethod
    def _disk_error(error):
        if error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112):
            return DiskError("暫存磁碟空間不足")
        return DiskError(f"無法寫入暫存檔: {error}")

    def _follow(self, stop):
        """直播: 持續把清單的新片段加入佇列，直到關台。"""
        try:
            for segments in self.feed.updates(stop):
                with self._cond:
                    self.segments.extend(segments)
                    self._queue.extend(segments)
                    self._cond.notify_all()
        finally:
            with self._cond:
                self._open = False


class LiveFeed:
    """輪詢直播中的清單。出現 ENDLIST，或太久沒有新片段時結束。"""

    def __init__(self, client, playlist, interval=8, idle_limit=600, refresh=None):
        self.client, self.playlist = client, playlist
        self.interval, self.idle_limit = interval, idle_limit
        self.refresh = refresh
        self.ended = playlist.ended
        self.expired = False

    def updates(self, stop):
        known = {s.key for s in self.playlist.segments}
        last_new, gone = time.monotonic(), 0
        last_refresh = 0.0
        refresh_cooldown = max(15.0, self.interval * 2)
        while not self.ended and not self.expired and not stop.is_set():
            try:
                body, final_url = self.client.get(self.playlist.url, {"Accept-Encoding": "gzip"})
                latest = pl.parse(body.decode("utf-8", "replace"), final_url)
                gone = 0
            except (NetworkError, HttpStatusError, pl.PlaylistError) as error:
                # 斷網或電腦剛從睡眠醒來不代表關台，要繼續等；遇到 403/404 先嘗試換發授權網址
                latest = None
                if getattr(error, "status", 0) in GONE:
                    gone += 1
                    now = time.monotonic()
                    if self.refresh and gone >= 2 and now - last_refresh >= refresh_cooldown:
                        last_refresh = now
                        refreshed = self.refresh()
                        if isinstance(refreshed, str) and refreshed:
                            self.playlist.url = refreshed
                            gone = 0
                            continue
                        if refreshed is False:
                            self.ended = True
                            break
                    if gone >= 20:
                        if self.refresh:
                            self.expired = True
                            break
                        self.ended = True
                else:
                    gone = 0
            if latest:
                if self.playlist.inherited_query:
                    pl.apply_query(latest, self.playlist.inherited_query)
                fresh = [s for s in latest.segments if s.key not in known]
                if fresh:
                    last_new = time.monotonic()
                    self._renumber(fresh)
                    known.update(s.key for s in fresh)
                    yield fresh
                self.ended = latest.ended or time.monotonic() - last_new > self.idle_limit
            if not self.ended and not self.expired:
                stop.wait(self.interval)

    def _renumber(self, fresh):
        """接在既有片段之後編號，即使伺服器的清單改成滑動視窗也不會覆蓋舊檔。"""
        last = self.playlist.segments[-1]
        index, clock = last.index + 1, last.start + last.duration
        for seg in fresh:
            seg.index, seg.start = index, clock
            index, clock = index + 1, clock + seg.duration
