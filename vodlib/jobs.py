"""任務管理: 手動下載、自動錄製、自動抓 VOD。不含任何介面程式。"""
import itertools
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from . import files, package, playlist as pl, system
from .engine import Downloader, LiveFeed, Stats
from .net import Client, HttpStatusError, NetworkError
from .twitch import RestrictedVodError, Twitch, TwitchError, VideoInfo, identify

KNOWN_ERRORS = (NetworkError, HttpStatusError, pl.PlaylistError, TwitchError, package.PackageError, OSError)
UNSORTED = "未分類"                # 查不到實況主的影片放這裡
REASONS = {
    "aborted": "已停止",
    "disk": "磁碟寫入失敗",
    "network": "網路長時間沒有回應",
    "expired": "連續多個片段遭拒 (403/404)，網址可能已過期",
    "completed": "部分片段下載失敗",
}
# 任務狀態
WAITING, ANALYZING, CONFIRM, RUNNING, PACKAGING, PAUSED, DONE, ERROR = (
    "waiting", "analyzing", "confirm", "running", "packaging", "paused", "done", "error")
ACTIVE = {WAITING, ANALYZING, RUNNING, PACKAGING}


@dataclass
class Streamer:
    login: str
    name: str = ""
    record: bool = True            # 開台自動錄製
    vod: bool = False              # 自動抓 VOD
    since: str = ""                # 只抓這個時間之後結束的 VOD，避免一勾選就把舊影片全部抓下來


def default_save_dir():
    return os.path.join(os.path.expanduser("~"), "Videos", "TwitchVOD")


@dataclass
class Settings:
    save_dir: str = field(default_factory=default_save_dir)
    temp_dir: str = ""             # 暫存分片位置；空白表示自動挑選空間足夠的 SSD
    workers: int = 16
    limit_mode: str = "game"       # 限速時機: game (玩遊戲時) / manual (一直限速) / off
    limit_mb: float = 3.0          # 所有任務合計的下載上限 (MB/s)
    watching: bool = True
    by_channel: bool = True        # 依實況主名稱分資料夾
    theme: str = ""                # light / dark / twitch；空白表示跟隨 Windows
    auth_token: str = ""           # 選填: Twitch auth-token (用於存取自己有訂閱權限的 VOD)
    folders: dict = field(default_factory=dict)     # 帳號 -> 資料夾，實況主改名後仍放在同一處
    streamers: list = field(default_factory=list)
    handled: list = field(default_factory=list)     # 已處理過的 VOD 編號，避免重複下載

    @classmethod
    def load(cls, path):
        settings = cls()
        settings._path = path
        settings._lock = threading.Lock()
        raw = files.read_json_dict(path)
        if raw is None:
            if os.path.exists(path):
                try:
                    os.replace(path, path + ".bad")     # 設定檔損壞: 留一份備查，並嘗試從 .bak / .tmp 復原
                except OSError:
                    pass
            for fallback in (path + ".bak", path + ".tmp"):
                raw = files.read_json_dict(fallback)
                if raw is not None:
                    try:
                        files.write_json_atomic(path, raw, indent=2, backup=False)
                    except OSError:
                        pass
                    break
            if raw is None:
                return settings
        for key in ("save_dir", "temp_dir", "workers", "limit_mode", "limit_mb", "watching", "by_channel", "theme", "auth_token", "folders", "handled"):
            setattr(settings, key, raw.get(key, getattr(settings, key)))
        if "limit_mb" not in raw and "game_limit_mb" in raw:        # 沿用舊版設定，舊版以 0 表示不限速
            old = raw["game_limit_mb"]
            settings.limit_mode, settings.limit_mb = ("game", old) if old > 0 else ("off", settings.limit_mb)
        fields = Streamer.__dataclass_fields__
        settings.streamers = [Streamer(**{k: v for k, v in s.items() if k in fields}) for s in raw.get("streamers", [])]
        return settings

    def save(self):
        with self._lock:
            files.write_json_atomic(self._path, asdict(self), indent=2, backup=True)

    def channel_folder(self, login, channel):
        """實況主的資料夾名稱，第一次使用時記下來。"""
        if not login:
            return files.safe_name(channel) if channel else UNSORTED
        if login in self.folders:
            return self.folders[login]
        if channel == login:        # 標題查詢失敗時只有帳號: 先沿用清單裡的顯示名稱，不記錄
            channel = next((s.name for s in self.streamers if s.login == login and s.name), login)
        name = files.safe_name(channel or login)
        if name.lower() in (used.lower() for used in self.folders.values()):
            name = f"{name} ({login})"                  # 不同帳號剛好同名
        if channel != login:
            self.folders = {**self.folders, login: name}
            self.save()
        return name

    def mark_handled(self, video_id):
        if video_id and video_id not in self.handled:
            self.handled = (self.handled + [video_id])[-2000:]
            self.save()

    def clear_live_handled(self, login):
        """移除指定實況主已處理的即時串流紀錄，讓重加或重勾錄製後可立即再錄。"""
        login = login.lower()
        prefix, exact = f"live:{login}:", f"live:{login}"
        cleaned = [item for item in self.handled if item != exact and not item.startswith(prefix)]
        if len(cleaned) != len(self.handled):
            self.handled = cleaned
            self.save()


class Job:
    _numbers = itertools.count(1)

    def __init__(self, source="", auto=False, video_id="", name=""):
        self.id = next(self._numbers)
        self.source, self.auto, self.video_id, self.name = source, auto, video_id, name
        self.state, self.message = WAITING, ""
        self.live = False
        self.folder = ""                       # 分類資料夾名稱
        self.playlist = self.report = self.work = None
        self.stats, self.output = Stats(), ""
        self.init_files = {}
        self.choice = "continue"               # 暫停後使用者的決定: continue / keep
        self.thread = None
        self.leftover = False                  # 上次執行留下的暫存，只能合併或刪除
        self.need_reanalyze = False            # 續傳時需先重新取得清單，再接續已下載的分片
        self.notice = ""                       # 開始錄製後持續顯示的提醒 (例: 訂閱限定 VOD 已改錄即時串流)
        self.auth_needed = False               # 手動任務因訂閱限定失敗，供介面提示是否開啟帳號授權
        self.stop = threading.Event()

    @property
    def segments(self):
        return self.playlist.segments if self.playlist else []

    def summary(self):
        """完成後的片段統計。"""
        done = [s for s in self.segments if s.state == "done"]
        muted = [s for s in done if s.kind == "muted"]
        text = f"共 {len(done)} 片，原音 {len(done) - len(muted)}，消音版 {len(muted)}"
        skipped = len(self.segments) - len(done)
        return text + (f"，缺少 {skipped}" if skipped else "")


class Manager:
    def __init__(self, settings, ffmpeg, twitch=None, game=None, poll_seconds=15, temp_root=None):
        self.settings, self.ffmpeg = settings, ffmpeg
        self.twitch = twitch or Twitch(Client(), auth_token=lambda: self.settings.auth_token)
        self.game = game or system.GameMonitor()
        self.limiter = system.RateLimiter(self.current_limit)
        self.poll_seconds, self.temp_root = poll_seconds, temp_root
        self.jobs, self.events = [], []         # events: 待顯示的 (標題, 內容, 任務)
        self.status = {}                        # login -> 顯示文字
        self.watch_error = ""
        self.lock = threading.RLock()
        self.closing = threading.Event()
        self._poll_now = threading.Event()
        self._download_active = None            # 目前占用下載名額的非直播任務 (None 表示空閒)
        self._package_slot = threading.Semaphore(1)     # 同時封裝多支只會讓硬碟更慢
        self._retry_after = {}
        self.restricted_channels = set()                # VOD 為訂閱者限定而改錄即時串流的頻道

    def current_limit(self):
        """目前的下載上限 (每秒位元組)，0 表示不限速。"""
        mode = self.settings.limit_mode
        active = mode == "manual" or mode == "game" and self.game.playing
        return self.settings.limit_mb * 1048576 if active else 0

    # ---- 任務操作 (由介面呼叫) ----
    def add(self, source, auto=False, video_id="", name="", live=False):
        job = Job(source, auto, video_id, name)
        job.live = live
        with self.lock:
            self.jobs.append(job)
        self._start(job, self._analyze_then_run)
        return job

    def confirm(self, job, name):
        job.name = files.safe_name(name, job.name)
        self._start(job, self._run)

    def request_stop(self, job):
        if job.state in ACTIVE and job.state != PACKAGING:
            job.stop.set()

    def resume(self, job, keep_only=False):
        """繼續下載；keep_only 則直接合併已下載的部分。"""
        if job.state not in (PAUSED, ERROR):
            return
        job.choice = "keep" if keep_only or job.leftover else "continue"
        if job.choice == "keep":
            self._start(job, self._run)
            return
        if job.need_reanalyze:
            self._start(job, self._resume_leftover)
            return
        for seg in job.segments:
            if seg.state == "lost":
                seg.choice, seg.downgraded = 0, False
            if seg.state in ("lost", "failed"):
                seg.state = "unknown"
        self._start(job, self._run if job.playlist else self._analyze_then_run)

    def discard(self, job):
        """刪除任務與它的暫存分片。已完成的影片不會被刪除。"""
        if job.state in ACTIVE:
            return False
        if job.work:
            if not job.work.remove():
                job.message = f"部分暫存檔無法刪除: {job.work.path}"
                return False
            job.work = None
        if job.auto and job.video_id:
            self.settings.mark_handled(job.video_id)    # 使用者不要的錄影，不再自動重抓
        with self.lock:
            if job in self.jobs:
                self.jobs.remove(job)
        return True

    def load_leftovers(self, auto_resume=True):
        """把上次沒完成的暫存列成任務。有記錄來源網址時自動在背景續傳，否則由使用者決定合併或刪除。"""
        if self.temp_root:
            roots = [self.temp_root]
        else:
            roots = files.temp_roots(self.settings.save_dir)
            if self.settings.temp_dir:
                roots = [self.settings.temp_dir] + roots
        for work in files.find_leftovers(roots):
            names = work.segment_files()
            if not names:
                work.remove()
                continue
            info = work.read_info()
            source = str(info.get("source") or "")
            resumable = bool(source and identify(source))
            job = Job(
                source=source,
                auto=bool(info.get("auto")),
                video_id=str(info.get("video_id") or ""),
                name=work.name,
            )
            job.live = bool(info.get("live"))
            has_init = os.path.isfile(os.path.join(work.path, "init_0.mp4"))
            job.init_files = {"init": "init_0.mp4"} if has_init else {}
            job.playlist = pl.Playlist("", [
                pl.Segment(index=int(n[4:10]), start=0, duration=10.0 if has_init else 0.0, url="", mark="",
                           candidates=[("plain", "")], init_url="init" if has_init else "",
                           state="done", file=n, size=os.path.getsize(os.path.join(work.path, n))) for n in names], ended=True)
            job.work, job.state, job.folder = work, PAUSED, work.folder_name
            if job.folder and job.folder not in self.settings.folders.values():     # 可能只有帳號，換成顯示名稱
                job.folder = self.settings.channel_folder(job.folder.lower(), job.folder.lower())
            job.stats = Stats(bytes=sum(s.size for s in job.segments), done=len(names), total=len(names))
            if resumable:
                job.leftover = False
                job.need_reanalyze = True
                job.message = "正在恢復上次未完成的下載…" if auto_resume else "上次未完成的下載，可按「繼續」自動續傳，或保留合併／刪除"
            else:
                job.leftover = True
                job.message = "上次未完成的下載，可保留合併或刪除"
            with self.lock:
                self.jobs.append(job)
            if resumable and auto_resume:
                self._start(job, self._resume_leftover)

    def active(self):
        with self.lock:
            return [j for j in self.jobs if j.state in ACTIVE]

    def move_jobs(self, job_ids, delta):
        """把選取的任務在序列中上移 (delta=-1) 或下移 (delta=1)，維持相對順序。"""
        targets = set(job_ids)
        if not targets or delta not in (-1, 1):
            return False
        moved = False
        with self.lock:
            indices = range(1, len(self.jobs)) if delta < 0 else range(len(self.jobs) - 2, -1, -1)
            for idx in indices:
                other = idx + delta
                if self.jobs[idx].id in targets and self.jobs[other].id not in targets:
                    self.jobs[idx], self.jobs[other] = self.jobs[other], self.jobs[idx]
                    moved = True
        return moved

    def shutdown(self):
        """停止全部任務。已下載的分片保留在暫存，下次啟動可合併。"""
        self.closing.set()
        self._poll_now.set()
        for job in self.active():
            job.stop.set()
        for job in list(self.jobs):
            if job.thread:
                job.thread.join(5)
            if job.work:
                job.work.release()

    # ---- 任務執行 (背景執行緒) ----
    def _start(self, job, target):
        job.stop.clear()
        job.state, job.message = WAITING, ""
        job.thread = threading.Thread(target=self._guard, args=(job, target), daemon=True)
        job.thread.start()

    def _guard(self, job, target):
        try:
            target(job)
        except KNOWN_ERRORS as error:
            self._fail(job, str(error))
        except Exception as error:               # 程式錯誤也要顯示出來，不能讓任務無聲消失
            self._fail(job, f"程式錯誤: {type(error).__name__}: {error}")

    def _fail(self, job, text):
        job.message, job.state = text, ERROR
        repeated = job.auto and job.video_id in self._retry_after
        if job.auto:
            self._retry_after[job.video_id] = time.monotonic() + 600
        if not repeated:                         # 自動任務每 10 分鐘重試，只通知第一次
            self._notify("任務失敗", f"{job.name or job.source}\n{text}", job)

    def output_dir(self, job):
        """影片要存放的資料夾。封裝當下才決定，所以中途切換分類設定也有效。"""
        if not self.settings.by_channel:
            return self.settings.save_dir
        return os.path.join(self.settings.save_dir, job.folder or UNSORTED)

    @staticmethod
    def _ensure_dir(directory):
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as error:
            raise package.PackageError(
                f"無法使用儲存位置 {directory}，請確認磁碟已接上後按「繼續」({error.strerror})") from error

    def _notify(self, title, text, job=None):
        with self.lock:
            self.events.append((title, text, job))

    def _analyze_then_run(self, job):
        job.state = ANALYZING
        with Client() as client:
            ready = self._analyze(job, client)
        if ready and job.auto:
            self._run(job)
        elif ready:
            job.state = CONFIRM

    def _analyze(self, job, client):
        """取得清單、標題與修復報告。回傳 False 代表使用者取消。"""
        job.notice, job.auth_needed = "", False
        kind, value = identify(job.source) or (None, None)
        if kind == "video":
            try:
                url, info = self.twitch.video(value)
            except RestrictedVodError:
                job.auth_needed = True
                raise
            job.video_id = value
        elif kind == "channel":
            url, info = self.twitch.live(value)
        elif kind == "m3u8":
            url, info = value, None
        else:
            raise TwitchError("無法辨識的網址。可用: .m3u8 網址、twitch.tv/videos/編號、twitch.tv/頻道")
        fell_back = kind == "channel" and bool(getattr(info, "sub_only_vod", False))
        try:
            playlist = pl.fetch(client, url)
        except HttpStatusError as error:
            # VOD 清單 403 (例如訂閱者限定 VOD) 且為直播頻道時，退回公開即時串流
            if kind == "channel" and error.status == 403:
                fell_back = True
                url, info = self.twitch.stream(value)
                playlist = pl.fetch(client, url)
            else:
                raise
        if kind == "channel":
            if fell_back:
                self.restricted_channels.add(value)
                self.status[value] = "● 直播中 (訂閱限定 VOD，改即時串流)"
                job.notice = "此台 VOD 為訂閱者限定，已自動改錄公開即時串流（可點下方「帳號授權…」設定訂閱帳號以回抓開台前片段）"
            else:
                self.restricted_channels.discard(value)
        info = info or self.twitch.describe(playlist.url) or VideoInfo()
        pl.inherit_query_if_needed(client, playlist)
        job.playlist, job.live = playlist, not playlist.ended
        job.name = job.name or files.safe_name(info.file_name)
        job.folder = self.settings.channel_folder(info.login, info.channel)

        def progress(done, total):
            job.stats = Stats(done=done, total=total, percent=100 * done / total)

        if not pl.probe_all(client, playlist.segments, threading.Event(), workers=8 if job.auto else 32,
                            on_progress=progress, should_abort=job.stop.is_set):
            job.playlist, job.state, job.message = None, PAUSED, "已取消分析"
            return False
        job.report = pl.make_report(playlist.segments)
        job.stats = Stats(total=len(playlist.segments))
        if len(job.report.missing) == job.report.total:
            job.playlist = None
            raise pl.PlaylistError("所有片段都無法取得 (403/404)，網址可能已過期或影片已被刪除")
        if job.report.unknown == job.report.total:
            job.playlist = None
            raise NetworkError("所有片段都連線失敗，請檢查網路")
        return True

    def _run(self, job):
        if job.choice == "keep":
            self._package(job)
            return
        if job.live:
            if self._download_only(job):
                self._package(job)
            return
        job.state = WAITING
        while not self._try_acquire_download_slot(job):
            if job.stop.is_set():
                job.state, job.message = PAUSED, REASONS["aborted"]
                return
            job.stop.wait(0.25)
        try:
            proceed = self._download_only(job)
        finally:
            with self.lock:
                if self._download_active is job:
                    self._download_active = None
        if proceed:
            self._package(job)

    def _try_acquire_download_slot(self, job):
        """非直播任務依 self.jobs 序列順序取得下載名額，讓調整序列能實際決定下一個下載。"""
        with self.lock:
            if self._download_active is not None:
                return False
            first_waiting = next((j for j in self.jobs if j.state == WAITING and not j.live), None)
            if first_waiting is not None and first_waiting is not job:
                return False
            self._download_active = job
            return True

    def _download_only(self, job):
        """回傳 True 表示可以封裝；否則任務已轉為暫停。"""
        with Client() as client:
            return self._download_with(client, job)

    def _resume_leftover(self, job):
        """重新取得清單並沿用磁碟上已完成的分片，只補抓缺少的片段。"""
        job.state, job.message = ANALYZING, "正在恢復上次未完成的下載…"
        existing = {s.index: s for s in job.segments if s.state == "done"}
        saved_playlist = job.playlist
        try:
            with Client() as client:
                kind, value = identify(job.source) or (None, None)
                if kind == "video":
                    url, info = self.twitch.video(value)
                    job.video_id = value
                elif kind == "channel":
                    url, info = self.twitch.live(value)
                elif kind == "m3u8":
                    url, info = value, None
                else:
                    raise TwitchError("無法辨識的網址")
                playlist = pl.fetch(client, url)
                info = info or self.twitch.describe(playlist.url) or VideoInfo()
                pl.inherit_query_if_needed(client, playlist)
                if not job.folder and (info.login or info.channel):
                    job.folder = self.settings.channel_folder(info.login, info.channel)
                if kind == "channel" and not playlist.ended and existing:
                    # 即時串流是滑動視窗，索引從 0 重算；保留已錄分片並把新片段接在後面
                    kept = list(existing.values())
                    next_index = max(existing) + 1
                    for offset, seg in enumerate(playlist.segments):
                        seg.index = next_index + offset
                    playlist.segments = kept + playlist.segments
                    pending = playlist.segments[len(kept):]
                else:
                    for seg in playlist.segments:
                        done = existing.get(seg.index)
                        if done:
                            seg.state, seg.file, seg.size = "done", done.file, done.size
                    pending = [s for s in playlist.segments if s.state != "done"]

                def progress(done_count, total_count):
                    done_total = len(existing) + done_count
                    all_total = max(1, len(existing) + total_count)
                    job.stats = Stats(bytes=sum(s.size for s in existing.values()),
                                      done=done_total, total=all_total, percent=100 * done_total / all_total)

                if pending and not pl.probe_all(client, pending, threading.Event(), workers=8 if job.auto else 32,
                                                on_progress=progress, should_abort=job.stop.is_set):
                    job.playlist = saved_playlist
                    job.need_reanalyze = True
                    job.state, job.message = PAUSED, "已取消恢復下載，可按「繼續」重試或「保留並合併」"
                    return
                if not pending:
                    job.stats = Stats(bytes=sum(s.size for s in existing.values()),
                                      done=len(existing), total=len(playlist.segments), percent=100.0)
                else:
                    job.stats = Stats(bytes=sum(s.size for s in existing.values()),
                                      done=sum(s.state == "done" for s in playlist.segments),
                                      total=len(playlist.segments))
                job.playlist, job.live = playlist, not playlist.ended
                job.report = pl.make_report(playlist.segments)
                job.need_reanalyze = False
                if job.work:
                    job.work.update_info(live=job.live, folder=job.folder, video_id=job.video_id)
        except KNOWN_ERRORS as error:
            job.playlist = saved_playlist
            job.need_reanalyze = True
            self._fail(job, f"自動續傳失敗 (可按「繼續」重試，或「保留並合併」): {error}")
            return
        self._run(job)

    def _download_with(self, client, job):
        self._ensure_dir(self.settings.save_dir)
        if not job.work:
            estimate = job.report.bytes if job.report else 0
            needed = estimate * 3 // 2 + 30 * 1024 ** 3 if job.live else estimate
            root = self.temp_root or self.settings.temp_dir or files.choose_temp_root(self.settings.save_dir, needed)
            self._ensure_dir(root)
            job.work = files.WorkFolder.create(
                root, job.name, job.folder,
                source=job.source, video_id=job.video_id, auto=job.auto, live=job.live,
            )
        job.init_files = package.save_init_files(client, job.segments, job.work.path, job.init_files)
        job.state, job.message = RUNNING, job.notice
        # 停掉錄製再繼續時需要重新追蹤清單，所以每次都建立新的 feed
        feed = LiveFeed(client, job.playlist, interval=30 if job.auto else 10) if job.live else None
        background = job.auto or job.live
        engine = Downloader(client, job.segments, job.work.path, feed=feed, background=background, limiter=self.limiter,
                            workers=4 if background else self.settings.workers)

        def progress(stats):
            job.stats = stats

        retried, outages = False, 0
        while True:
            reason = engine.run(job.stop.is_set, progress)
            if feed and feed.ended:
                job.live = False
                engine.feed = None
            problems = [s for s in job.segments if s.state in ("failed", "lost")]
            if reason == "completed" and not any(s.state == "failed" for s in problems) and (not problems or job.auto):
                return True
            # 無人看管的任務: 等一下再補抓一次，仍缺片就保留已有的部分，不要卡在那裡等人
            if not job.auto or reason in ("aborted", "expired"):
                break
            if reason == "network" and outages < 120:
                outages += 1                     # 斷網時每分鐘重試，最多約 6 小時
            elif retried:
                break
            else:
                retried = True
            job.message = REASONS[reason] + "，稍後自動重試"
            if job.stop.wait(60):
                reason = "aborted"
                break
            for seg in problems:
                if seg.state == "failed":
                    seg.state = "unknown"
        done = any(s.state == "done" for s in job.segments)
        if job.auto and reason in ("completed", "expired") and done:
            return True
        job.state = PAUSED
        job.message = REASONS[reason] + (f": {engine.disk_message}" if engine.disk_message else "")
        if reason != "aborted":
            self._notify("下載已暫停", f"{job.name}\n{job.message}", job)
        return False

    def _package(self, job):
        # 封裝會大量讀寫硬碟，玩遊戲時先等一等。分片已安全存在暫存裡，不急。
        job.state = PACKAGING
        while self.game.playing and not self.closing.is_set():
            job.message = "等待遊戲結束後再封裝"
            self.closing.wait(3)
        with self._package_slot:
            if self.closing.is_set():
                job.state, job.message = PAUSED, "尚未封裝"
                return
            job.message = ""
            missing = [s for s in job.segments if s.init_url and s.init_url not in job.init_files]
            if missing:
                with Client() as client:
                    job.init_files = package.save_init_files(client, missing, job.work.path, job.init_files)
            directory = self.output_dir(job)
            self._ensure_dir(directory)
            output = files.unique_path(directory, job.name)

            def progress(percent):
                job.stats = Stats(bytes=job.stats.bytes, percent=percent, done=job.stats.done, total=job.stats.total)

            package.package(self.ffmpeg, job.segments, job.work.path, output, job.init_files, progress,
                            background=job.auto or self.game.playing, stopped=self.closing.is_set)
        job.output = output
        job.work.remove()
        job.work = None
        if job.video_id:
            self.settings.mark_handled(job.video_id)
        job.message = "已合併" if job.leftover else job.summary()
        job.state = DONE
        self._notify("錄製完成" if job.auto else "影片下載完成", os.path.basename(output), job)

    # ---- 監看直播主 ----
    def start_watching(self):
        threading.Thread(target=self._watch, daemon=True).start()

    def poll_soon(self):
        self._poll_now.set()

    def on_auth_changed(self):
        """更新或清除 auth-token 後，重置訂閱限定狀態並立即重查。"""
        self.restricted_channels.clear()
        self._retry_after.clear()
        self.poll_soon()

    def forget_live(self, login):
        """清除指定實況主的即時串流已處理紀錄與重試冷卻。"""
        login = login.lower()
        prefix, exact = f"live:{login}:", f"live:{login}"
        self.settings.clear_live_handled(login)
        for key in list(self._retry_after):
            if key == exact or key.startswith(prefix):
                self._retry_after.pop(key, None)

    def _watch(self):
        system.lower_thread_priority()
        while not self.closing.is_set():
            self._poll_now.clear()
            if self.settings.watching and self.settings.streamers:
                try:
                    self.check_streamers()
                    self.watch_error = ""
                except KNOWN_ERRORS as error:
                    self.watch_error = f"查詢直播狀態失敗: {error}"
                except (KeyError, TypeError, ValueError) as error:
                    self.watch_error = f"Twitch 回應格式不符: {error}"
            self._poll_now.wait(self.poll_seconds)

    def check_streamers(self):
        """一次查詢全部直播主，並為需要的影片建立任務。"""
        streamers = {s.login: s for s in list(self.settings.streamers)}
        for channel in self.twitch.channels(list(streamers)):
            streamer = streamers.get(channel.login)
            if not streamer:
                continue
            streamer.name = channel.name or streamer.name
            recording = next((v for v in channel.videos if v.recording), None)
            if not channel.online:
                self.restricted_channels.discard(channel.login)
                self.status[channel.login] = "離線"
            elif recording and channel.login in self.restricted_channels:
                self.status[channel.login] = "● 直播中 (訂閱限定 VOD，改即時串流)"
            elif recording:
                self.status[channel.login] = "● 直播中"
            else:
                self.status[channel.login] = "● 直播中 (即時串流，無 VOD)"
            if streamer.record and channel.online:
                if recording:
                    self._auto_add(recording.id, live=True, login=channel.login)
                else:
                    live_id = f"live:{channel.login}:{channel.stream_id}" if channel.stream_id else f"live:{channel.login}"
                    self._auto_add_live(channel.login, live_id, channel.name or channel.login)
            if streamer.vod:
                since = datetime.fromisoformat(streamer.since) if streamer.since else datetime.now(timezone.utc)
                for video in channel.videos:
                    if not video.recording and video.ended > since:
                        self._auto_add(video.id, live=False)

    def _auto_add(self, video_id, live, login=""):
        if video_id in self.settings.handled or time.monotonic() < self._retry_after.get(video_id, 0):
            return
        with self.lock:
            same = [j for j in self.jobs if j.video_id == video_id]
            if any(j.state != ERROR or j.work for j in same):
                return                          # 已在處理，或等待使用者決定
            for job in same:
                self.jobs.remove(job)
        # 直播自動錄製改用頻道網址，遇訂閱者限定 VOD 時 live() 會自動退回公開即時串流
        source = f"https://www.twitch.tv/{login}" if live and login else f"https://www.twitch.tv/videos/{video_id}"
        self.add(source, auto=True, video_id=video_id, live=live)

    def _auto_add_live(self, login, live_id, name=""):
        if live_id in self.settings.handled or time.monotonic() < self._retry_after.get(live_id, 0):
            return
        with self.lock:
            same = [j for j in self.jobs if j.video_id == live_id]
            if any(j.state != ERROR or j.work for j in same):
                return
            for job in same:
                self.jobs.remove(job)
        job = self.add(f"https://www.twitch.tv/{login}", auto=True, video_id=live_id, live=True)
        self._notify(
            "即時串流錄製（無 VOD）",
            f"{name or login} 未開啟 VOD 自動存檔，已改從現在開始錄製，無法回抓開台前的內容。",
            job,
        )
