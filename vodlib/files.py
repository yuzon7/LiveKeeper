"""檔名、暫存資料夾與磁碟選擇。"""
import ctypes
import json
import os
import re
import shutil
import string
import time
import uuid
from datetime import datetime

TEMP_PREFIX = ".m3u8tmp_"
LOCK_NAME = ".m3u8dl.lock"
INFO_NAME = "info.json"
RESERVE_BYTES = 20 * 1024 ** 3          # 暫存 SSD 至少要保留的空間
SEGMENT_FILE = re.compile(r"seg_\d{6}\.(ts|mp4|m4s)")


def _write_bytes_durable(path, payload):
    temporary = path + ".tmp"
    with open(temporary, "wb") as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


def read_json_dict(path):
    """讀取並驗證 JSON dict；不存在、損壞或型別不符時回傳 None。"""
    try:
        with open(path, encoding="utf-8") as source:
            data = json.load(source)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_json_atomic(path, data, *, indent=None, backup=False):
    """先在記憶體序列化並 fsync 落盤再原子替換；開啟 backup 時只備份已驗證正常的舊檔。"""
    payload = json.dumps(data, ensure_ascii=False, indent=indent).encode("utf-8")
    if backup and os.path.exists(path):
        try:
            with open(path, "rb") as existing:
                existing_bytes = existing.read()
            parsed = json.loads(existing_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                _write_bytes_durable(path + ".bak", existing_bytes)
        except (OSError, ValueError):
            pass
    _write_bytes_durable(path, payload)


def app_data_dir(app_name="LiveKeeper"):
    """取得並建立使用者專屬的設定與執行期資料目錄 (%APPDATA%\\LiveKeeper)。"""
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    path = os.path.join(base, app_name)
    os.makedirs(path, exist_ok=True)
    return path


def migrate_legacy_settings(legacy_dir, data_dir):
    """首次升級至 APPDATA 時，自動把程式資料夾旁的舊 settings.json (.bak) 複製過去。"""
    if not legacy_dir or os.path.normcase(os.path.abspath(legacy_dir)) == os.path.normcase(os.path.abspath(data_dir)):
        return False
    dst = os.path.join(data_dir, "settings.json")
    src = os.path.join(legacy_dir, "settings.json")
    if os.path.exists(dst):
        return False
    if not (os.path.isfile(src) or os.path.isfile(src + ".bak")):
        return False
    os.makedirs(data_dir, exist_ok=True)
    for suffix in ("", ".bak"):
        if os.path.isfile(src + suffix):
            shutil.copy2(src + suffix, dst + suffix)
    return True


def is_valid_segment(path):
    """快速檢查分片是否非空、尾端非全 0x00 損壞，且具備合法 TS / MP4 標頭。"""
    try:
        if not os.path.isfile(path):
            return False
        size = os.path.getsize(path)
        if size <= 0:
            return False
        with open(path, "rb") as source:
            head = source.read(min(size, 564))
            source.seek(max(0, size - 188))
            tail = source.read(188)
    except OSError:
        return False
    if not any(tail):
        return False
    ext = os.path.splitext(path)[1].lower()
    if ext == ".ts":
        return size >= 188 and head[0] == 0x47 and (size < 376 or head[188] == 0x47)
    if ext in (".mp4", ".m4s"):
        return (size >= 16 and head[4:8] in (
            b"ftyp", b"styp", b"moof", b"sidx", b"mdat", b"free", b"prft", b"emsg", b"moov",
        ))
    return True


# ---- 檔名 ----
def safe_name(name, fallback=None):
    """只處理 Windows 不允許的情況；& % ' ( ) 空格、中文與表情符號都保留。"""
    clean = re.sub(r"\.mp4$", "", name.strip(), flags=re.I)
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", clean)
    clean = re.sub(r"\s+", " ", clean)[:120].strip().rstrip(". ")
    if re.fullmatch(r"(CON|PRN|AUX|NUL|COM\d|LPT\d)(\..*)?", clean, re.I):
        clean = "_" + clean
    return clean or fallback or datetime.now().strftime("twitch_vod_%Y%m%d_%H%M%S")


def unique_path(directory, name):
    path, number = os.path.join(directory, f"{name}.mp4"), 1
    while os.path.exists(path):
        path, number = os.path.join(directory, f"{name}_{number}.mp4"), number + 1
    return path


# ---- 暫存位置 ----
def is_ssd(drive):
    """詢問 Windows 該磁碟是否沒有尋軌延遲。無法判斷時視為 HDD。"""
    class Query(ctypes.Structure):
        _fields_ = [("property", ctypes.c_int), ("type", ctypes.c_int), ("extra", ctypes.c_byte * 4)]

    class Answer(ctypes.Structure):
        _fields_ = [("version", ctypes.c_ulong), ("size", ctypes.c_ulong), ("penalty", ctypes.c_byte)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    handle = kernel.CreateFileW(f"\\\\.\\{drive[0]}:", 0, 3, None, 3, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        return False
    try:
        query, answer, size = Query(property=7, type=0), Answer(penalty=1), ctypes.c_ulong()
        ok = kernel.DeviceIoControl(ctypes.c_void_p(handle), 0x2D1400, ctypes.byref(query), ctypes.sizeof(query),
                                    ctypes.byref(answer), ctypes.sizeof(answer), ctypes.byref(size), None)
        return bool(ok) and answer.penalty == 0
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def temp_roots(save_dir):
    """可能放暫存的位置: 使用者的暫存資料夾、其他內建磁碟、儲存資料夾本身。"""
    local = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Temp", "TwitchVOD")
    roots = [local]
    kernel = ctypes.windll.kernel32
    for letter in string.ascii_uppercase:
        drive = f"{letter}:\\"
        if drive[0] not in (local[0].upper(), save_dir[0].upper()) and kernel.GetDriveTypeW(drive) == 3:
            roots.append(os.path.join(drive, "TwitchVOD_temp"))
    return roots + [save_dir]


def free_bytes(path):
    """回傳路徑所在磁碟的可用位元組數；無法查詢時回傳 None。"""
    if not path:
        return None
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    target = (drive + os.sep) if drive else path
    try:
        return shutil.disk_usage(target).free
    except OSError:
        return None


def choose_temp_root(save_dir, needed):
    """儲存位置是 HDD，或本身是 SSD 但可用空間不足時，把分片放到空間足夠的 SSD。

    封裝要同時讀分片、寫成品，同一顆 HDD 會因磁頭來回移動而慢上數倍。
    """
    threshold = needed + RESERVE_BYTES
    if is_ssd(save_dir):
        save_free = free_bytes(save_dir)
        if save_free is None or save_free >= threshold:
            return save_dir
    save_drive = os.path.splitdrive(os.path.abspath(save_dir))[0].upper()
    best, best_free = save_dir, 0
    for root in temp_roots(save_dir)[:-1]:
        if os.path.splitdrive(os.path.abspath(root))[0].upper() == save_drive:
            continue
        free = free_bytes(root)
        if free is None:
            continue
        if free >= threshold and free > best_free and is_ssd(root):
            best, best_free = root, free
    return best


# ---- 暫存資料夾 ----
class WorkFolder:
    """使用期間開著鎖定檔，藉此分辨「殘留」與「另一個視窗正在使用」。"""

    def __init__(self, path, lock):
        self.path, self._lock = path, lock

    @classmethod
    def create(cls, root, name, folder_name="", **extra):
        folder = os.path.join(root, f"{TEMP_PREFIX}{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}")
        os.makedirs(folder)
        work = cls(folder, lock_file(os.path.join(folder, LOCK_NAME), "wb"))
        work.update_info(name=name, folder=folder_name, **extra)
        return work

    def read_info(self):
        base = os.path.join(self.path, INFO_NAME)
        for candidate in (base, base + ".bak", base + ".tmp"):
            data = read_json_dict(candidate)
            if data is not None:
                return data
        return {}

    def update_info(self, **fields):
        info = self.read_info()
        info.update(fields)
        write_json_atomic(os.path.join(self.path, INFO_NAME), info, backup=True)

    def _info(self, key):
        return str(self.read_info().get(key) or "")

    @property
    def name(self):
        name = self._info("name")
        return safe_name(name) if name else "recovered_" + os.path.basename(self.path)[len(TEMP_PREFIX):]

    @property
    def folder_name(self):
        """影片完成後要放進的分類資料夾。"""
        name = self._info("folder")
        if not name:            # 舊版的暫存沒有記錄，改從「日期 實況主 - 標題」判斷
            match = re.match(r"\d{4}-\d\d-\d\d (.+?)(?: - |$)", self._info("name"))
            name = match[1] if match else ""
        return safe_name(name) if name else ""

    def segment_files(self):
        return sorted(f for f in os.listdir(self.path) if SEGMENT_FILE.fullmatch(f))

    def size(self):
        return sum(entry.stat().st_size for entry in os.scandir(self.path) if entry.is_file())

    def release(self):
        self._lock.close()

    def remove(self):
        self.release()
        for _ in range(10):             # 剛中斷的連線或防毒軟體可能短暫占用檔案
            shutil.rmtree(self.path, ignore_errors=True)
            if not os.path.exists(self.path):
                return True
            time.sleep(0.3)
        return False


def lock_file(path, mode):
    import msvcrt
    lock = open(path, mode)
    try:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        lock.close()
        raise
    return lock


def find_leftovers(roots):
    """找出沒有程式在使用的殘留暫存 (名稱相符且含本程式的鎖定檔)。不會自動刪除。"""
    found = []
    for root in dict.fromkeys(roots):
        try:
            entries = [e.path for e in os.scandir(root) if e.is_dir() and e.name.startswith(TEMP_PREFIX)]
        except OSError:
            continue
        for path in sorted(entries):
            lock = os.path.join(path, LOCK_NAME)
            if os.path.isfile(lock):
                try:
                    found.append(WorkFolder(path, lock_file(lock, "r+b")))
                except OSError:
                    pass                # 另一個視窗正在使用
    return found
