"""以 ffmpeg 把分片無損封裝成 MP4。"""
import math
import os
import re
import shutil
import subprocess
import tempfile

from . import system
from .net import HttpStatusError, NetworkError

LEGACY_FFMPEG = r"C:\Users\yuzon7\Desktop\AutoSubSync-windows-amd64\_internal\resources\ffmpeg-bin"


class PackageError(Exception):
    pass


def find_ffmpeg(directories):
    """依序找指定資料夾，再找系統 PATH。"""
    for directory in directories:
        path = os.path.join(directory, "ffmpeg.exe")
        if os.path.isfile(path):
            return path
    return shutil.which("ffmpeg")


def save_init_files(client, segments, folder, known=None):
    """下載 fMP4 的 init 檔。回傳 {網址: 檔名}；一般 .ts 清單為空。"""
    files = dict(known or {})
    for url in dict.fromkeys(s.init_url for s in segments if s.init_url):
        if url in files:
            continue
        for attempt in range(4):
            try:
                body, _ = client.get(url)
                break
            except (NetworkError, HttpStatusError):
                if attempt == 3:
                    raise
        name = f"init_{len(files)}.mp4"
        with open(os.path.join(folder, name), "wb") as output:
            output.write(body)
        files[url] = name
    return files


def write_list(segments, folder, init_files):
    """產生 ffmpeg 的輸入清單，回傳輸入參數。清單只含程式自訂的檔名。"""
    if init_files:      # fMP4 分片無法單獨解析，改用本機 M3U8 讀取
        longest = math.ceil(max(s.duration for s in segments))
        lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-PLAYLIST-TYPE:VOD", f"#EXT-X-TARGETDURATION:{longest}"]
        current = None
        for seg in segments:
            init = init_files.get(seg.init_url)
            if init and init != current:
                lines.append(f'#EXT-X-MAP:URI="{init}"')
                current = init
            lines += [f"#EXTINF:{seg.duration:.6f},", seg.file]
        lines.append("#EXT-X-ENDLIST")
        name, arguments = "local.m3u8", ["-allowed_extensions", "ALL"]
    else:
        lines = ["ffconcat version 1.0"]
        for seg in segments:
            lines.append(f"file '{seg.file}'")
            if seg.duration > 0:
                lines.append(f"duration {seg.duration:.6f}")
        name, arguments = "concat.txt", ["-f", "concat", "-safe", "0"]
    with open(os.path.join(folder, name), "w", encoding="utf-8", newline="\n") as output:
        output.write("\n".join(lines) + "\n")
    return arguments + ["-i", name]


def package(ffmpeg, segments, folder, output, init_files=None, on_progress=None, background=False, stopped=None):
    """封裝已完成的分片到 output (須為不存在的路徑)。失敗時不留下半成品。"""
    ready = sorted((s for s in segments if s.state == "done"), key=lambda s: s.index)
    if not ready:
        raise PackageError("沒有任何已下載完成的片段可以封裝")
    seconds = max(1.0, sum(s.duration for s in ready))
    command = [ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1",
               *write_list(ready, folder, init_files or {}),
               "-c", "copy", "-bsf:a", "aac_adtstoasc", "-f", "mp4", os.path.abspath(output)]
    success = False
    with tempfile.TemporaryFile() as errors:        # 用檔案接錯誤輸出，避免訊息過多時互相卡住
        process = subprocess.Popen(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=errors, creationflags=subprocess.CREATE_NO_WINDOW)
        if background:
            system.lower_process_priority(int(process._handle))
        try:
            for raw in process.stdout:
                if stopped and stopped():
                    raise PackageError("封裝已中斷，分片仍保留")
                match = re.match(rb"out_time=(\d+):(\d+):([\d.]+)", raw)
                if match and on_progress:
                    at = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
                    on_progress(min(100.0, 100 * at / seconds))
            code = process.wait()
            success = code == 0 and os.path.isfile(output)
            if not success:
                errors.seek(0)
                tail = errors.read().decode("utf-8", "replace").strip().splitlines()[-3:]
                raise PackageError(f"ffmpeg 封裝失敗 (代碼 {code})\n  " + "\n  ".join(tail))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
            if not success and os.path.isfile(output):
                os.remove(output)
