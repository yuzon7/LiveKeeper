"""M3U8 解析、雙標頭比對、候選網址、有聲版本探測與修復報告。"""
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from .net import GONE, HttpStatusError, NetworkError

SEGMENT_NAME = re.compile(r"^(?P<stem>.*?)(?:-(?P<mark>unmuted|muted))?(?P<ext>\.(?:ts|mp4|m4s))$")
AD_TITLE = re.compile(r"amazon|twitch-stitched-ad|stitched-ad", re.IGNORECASE)


class PlaylistError(Exception):
    """可以直接顯示給使用者的清單錯誤。"""


@dataclass
class Segment:
    index: int
    start: float
    duration: float
    url: str                     # 清單中的原始網址
    mark: str                    # 原始標記: '' / muted / unmuted
    candidates: list             # [(種類, 網址)]，依優先順序；種類為 plain / unmuted / muted
    init_url: str = ""           # fMP4 的 init 檔
    choice: int = 0              # 目前採用的候選
    state: str = "new"           # new -> ready/unknown/missing (探測) -> done/failed/lost (下載)
    size: int = 0
    file: str = ""
    downgraded: bool = False     # 下載途中才被迫改用消音版

    @property
    def kind(self):
        return self.candidates[self.choice][0]

    @property
    def key(self):
        """不含消音標記的檔名，用來辨認清單更新前後的同一片段。"""
        return urlsplit(self.candidates[0][1]).path


@dataclass
class Playlist:
    url: str
    segments: list = field(default_factory=list)
    variants: list = field(default_factory=list)
    ended: bool = False
    quality: str = ""
    inherited_query: str = ""
    target_duration: float = 0.0
    media_sequence: int = 0
    is_live_hls: bool = False

    @property
    def seconds(self):
        return sum(s.duration for s in self.segments)


def make_candidates(url):
    """依「無後綴 -> -unmuted -> -muted」產生候選，只改檔名、不動 query。

    原始項目必定等於其中一種，因此「原樣保留」的順位已包含在內。
    """
    path, mark, query = url.partition("?")
    match = SEGMENT_NAME.match(path)
    if not match:
        return [("plain", url)]
    stem, ext, tail = match["stem"], match["ext"], mark + query
    return [("plain", f"{stem}{ext}{tail}"),
            ("unmuted", f"{stem}-unmuted{ext}{tail}"),
            ("muted", f"{stem}-muted{ext}{tail}")]


def parse(text, base_url):
    text = text.lstrip("\ufeff \r\n\t")
    if not text.startswith("#EXTM3U"):
        raise PlaylistError("這個網址的內容不是 M3U8 清單")
    playlist = Playlist(base_url)
    duration = clock = 0.0
    init_url, stream_info = "", None
    in_ad = ad_seen_segment = in_scte35 = extinf_ad = False
    for line in (raw.strip() for raw in text.splitlines()):
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            match = re.match(r"#EXTINF:\s*([\d.]+)(?:,(.*))?", line)
            duration = float(match[1]) if match else 0.0
            title = match[2].strip() if match and match[2] else ""
            extinf_ad = bool(title and AD_TITLE.search(title))
        elif line.startswith("#EXT-X-STREAM-INF:"):
            stream_info = line
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            match = re.match(r"#EXT-X-TARGETDURATION:\s*([\d.]+)", line)
            if match:
                playlist.target_duration = float(match[1])
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            match = re.match(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", line)
            if match:
                playlist.media_sequence = int(match[1])
        elif line.startswith("#EXT-X-DATERANGE:"):
            upper = line.upper()
            if "SCTE35-IN" in upper:
                in_ad = ad_seen_segment = False
            elif "TWITCH-STITCHED-AD" in upper or "SCTE35-OUT" in upper:
                in_ad, ad_seen_segment = True, False
            else:
                in_ad = ad_seen_segment = False
        elif line.startswith("#EXT-X-SCTE35-OUT"):
            in_scte35 = True
        elif line.startswith("#EXT-X-SCTE35-IN"):
            in_scte35 = False
        elif line == "#EXT-X-DISCONTINUITY":
            if in_ad and ad_seen_segment:
                in_ad = ad_seen_segment = False
        elif line.startswith("#EXT-X-ENDLIST"):
            playlist.ended = True
        elif line.startswith("#EXT-X-MAP:"):
            match = re.search(r'URI="([^"]+)"', line)
            init_url = urljoin(base_url, match[1]) if match else ""
        elif line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line:
            raise PlaylistError("此清單為加密串流，本工具不支援")
        elif line.startswith("#EXT-X-BYTERANGE"):
            raise PlaylistError("此清單使用 BYTERANGE 分段格式，本工具不支援")
        elif line.startswith("#"):
            continue
        else:
            url = urljoin(base_url, line)
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https"):
                raise PlaylistError("清單含有不支援的位址")
            if stream_info is not None:
                playlist.variants.append((_quality(stream_info), url))
                stream_info = None
                continue
            path_lower = parts.path.lower()
            url_is_ad = (
                "/stitched-ad" in path_lower
                or "amazon-adsystem" in path_lower
                or "amazon-adsystem" in parts.netloc.lower()
            )
            if in_ad or in_scte35 or extinf_ad or url_is_ad:
                if in_ad:
                    ad_seen_segment = True
                duration = 0.0
                extinf_ad = False
                continue
            match = SEGMENT_NAME.match(parts.path)
            playlist.segments.append(Segment(
                index=len(playlist.segments), start=clock, duration=duration, url=url,
                mark=(match and match["mark"]) or "", candidates=make_candidates(url), init_url=init_url))
            clock += duration
            duration = 0.0
            extinf_ad = False
    return playlist


def _quality(info):
    """(像素數, 幀率, 位元率, 顯示文字)，可直接比較大小。"""
    size = re.search(r"RESOLUTION=(\d+)x(\d+)", info)
    fps = re.search(r"FRAME-RATE=([\d.]+)", info)
    rate = re.search(r"[:,]BANDWIDTH=(\d+)", info)
    pixels = int(size[1]) * int(size[2]) if size else 0
    fps, rate = float(fps[1]) if fps else 0.0, int(rate[1]) if rate else 0
    label = f"{size[1]}x{size[2]} " if size else ""
    return pixels, fps, rate, f"{label}{fps:g}fps {rate / 1e6:.1f} Mbps"


def fetch(client, url, depth=0):
    """以兩種 Accept-Encoding 各抓一次，採用消音標記較少的一份。

    片段數不同時以較完整的為準，避免選到被截斷的清單 (候選相同，不影響還原)。
    """
    found, error = [], None
    for encoding in ("deflate, gzip", ""):
        try:
            body, final_url = client.get(url, {"Accept-Encoding": encoding})
            found.append(parse(body.decode("utf-8", "replace"), final_url))
        except (NetworkError, HttpStatusError, PlaylistError) as failure:
            error = failure
    if not found:
        raise error
    for playlist in found:
        if playlist.variants:
            if depth >= 2:
                raise PlaylistError("Master 清單巢狀層數過多")
            quality, child_url = max(playlist.variants)
            child = fetch(client, child_url, depth + 1)
            child.quality = quality[3]
            return child
    best = min(found, key=lambda p: (-len(p.segments), sum(s.mark == "muted" for s in p.segments),
                                     sum(bool(s.mark) for s in p.segments)))
    if not best.segments:
        raise PlaylistError("清單內沒有任何影片片段")
    return best


def apply_query(playlist, query):
    """把清單的 ?token=... 附加到同一主機、且自己沒有 query 的分片網址。"""
    host = urlsplit(playlist.url).netloc

    def add(url):
        parts = urlsplit(url)
        return f"{url}?{query}" if url and parts.netloc == host and not parts.query else url

    for seg in playlist.segments:
        seg.candidates = [(kind, add(url)) for kind, url in seg.candidates]
        seg.init_url = add(seg.init_url)
    playlist.inherited_query = query


def inherit_query_if_needed(client, playlist):
    """標準上分片不繼承 token；只有「不帶拿不到、帶了拿得到」時才附加。"""
    query = urlsplit(playlist.url).query
    if not query:
        return False
    sample = playlist.segments[:3]
    if any(_first_available(client, [url for _, url in s.candidates]) is not False for s in sample):
        return False
    if not any(_first_available(client, [f"{url}?{query}" for _, url in s.candidates]) for s in sample):
        return False
    apply_query(playlist, query)
    return True


def _first_available(client, urls):
    """True=有可用的, False=全部明確不存在, None=無法判斷。"""
    for url in urls:
        try:
            status, _ = client.probe(url)
        except NetworkError:
            return None
        if status in (200, 206):
            return True
        if status not in GONE:
            return None
    return False


def probe_segment(client, seg, stop, attempts=3, backoff=0.5):
    """找出第一個可用的候選。只有 403/404/410 才換下一個；逾時或 5xx 不會誤退成消音版。"""
    for choice, (_, url) in enumerate(seg.candidates):
        seg.choice = choice
        for attempt in range(attempts):
            if stop.is_set():
                return
            try:
                status, size = client.probe(url)
            except NetworkError:
                status, size = 0, 0
            if status in (200, 206):
                seg.state, seg.size = "ready", size
                return
            if status in GONE:
                break
            if attempt + 1 < attempts:
                stop.wait(backoff * 2 ** attempt)
        else:
            seg.state = "unknown"
            return
    seg.state, seg.choice = "missing", 0


def probe_all(client, segments, stop, workers=32, on_progress=None, should_abort=None, backoff=0.5):
    """併發探測全部片段。回傳 False 代表使用者取消。"""
    with ThreadPoolExecutor(workers, thread_name_prefix="probe") as pool:
        tasks = [pool.submit(probe_segment, client, s, stop, backoff=backoff) for s in segments]
        while True:
            done = sum(t.done() for t in tasks)
            if on_progress:
                on_progress(done, len(tasks))
            if done == len(tasks):
                break
            if should_abort and should_abort():
                stop.set()
                for task in tasks:
                    task.cancel()
                client.abort()
                return False
            stop.wait(0.1)
        for task in tasks:
            task.result()       # 讓程式錯誤浮現，不要默默吞掉
    return True


def time_ranges(segments):
    """把相鄰片段合併成 [(開始秒, 結束秒)]。"""
    ranges, last = [], None
    for seg in sorted(segments, key=lambda s: s.index):
        if last is not None and seg.index == last + 1:
            ranges[-1] = (ranges[-1][0], seg.start + seg.duration)
        else:
            ranges.append((seg.start, seg.start + seg.duration))
        last = seg.index
    return ranges


@dataclass
class Report:
    total: int
    marked: int
    recovered: int
    locked: list
    missing: list
    unknown: int
    bytes: int

    @property
    def percent(self):
        return 100 * self.recovered / self.marked if self.marked else 0.0


def make_report(segments):
    ready = [s for s in segments if s.state == "ready"]
    missing = [s for s in segments if s.state == "missing"]
    sizes = [s.size for s in segments if s.size]
    average = sum(sizes) / len(sizes) if sizes else 0
    return Report(
        total=len(segments), marked=sum(bool(s.mark) for s in segments),
        recovered=sum(bool(s.mark) and s.kind != "muted" for s in ready),
        locked=[s for s in ready if s.kind == "muted"], missing=missing,
        unknown=sum(s.state == "unknown" for s in segments),
        bytes=int(average * (len(segments) - len(missing))))
