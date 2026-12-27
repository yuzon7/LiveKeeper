"""Windows 整合: 遊戲偵測、低優先權、防睡眠、限速、秘密加密與開機啟動。"""
import base64
import binascii
import ctypes
import os
import shlex
import subprocess
import sys
import threading
import time
import winreg
from ctypes import wintypes

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_user = ctypes.WinDLL("user32", use_last_error=True)
_crypt = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel.GetCurrentThread.restype = wintypes.HANDLE
_kernel.GetCurrentProcess.restype = wintypes.HANDLE
_kernel.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
_kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel.LocalFree.argtypes = [ctypes.c_void_p]
_kernel.LocalFree.restype = ctypes.c_void_p
_user.GetForegroundWindow.restype = wintypes.HWND
_user.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
_user.MonitorFromWindow.restype = wintypes.HMONITOR
_user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "LiveKeeper"
LEGACY_RUN_NAME = "TwitchVodRecorder"
TASK_NAME = "LiveKeeper"
_DPAPI_PREFIX = "dpapi:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


_crypt.CryptProtectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB),
    wintypes.LPCWSTR,
    ctypes.POINTER(_DATA_BLOB),
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(_DATA_BLOB),
]
_crypt.CryptProtectData.restype = wintypes.BOOL
_crypt.CryptUnprotectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB),
    ctypes.POINTER(wintypes.LPWSTR),
    ctypes.POINTER(_DATA_BLOB),
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(_DATA_BLOB),
]
_crypt.CryptUnprotectData.restype = wintypes.BOOL


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT), ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


_user.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MonitorInfo)]


def protect_secret(text):
    """以 Windows DPAPI 加密敏感字串 (如 auth-token)，只允許目前 Windows 使用者解密。"""
    if not text:
        return ""
    if text.startswith(_DPAPI_PREFIX):
        return text
    raw = text.encode("utf-8")
    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    if not _crypt.CryptProtectData(ctypes.byref(in_blob), "LiveKeeper", None, None, None,
                                   _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error(), "CryptProtectData failed")
    try:
        cipher = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
    return _DPAPI_PREFIX + base64.b64encode(cipher).decode("ascii")


def unprotect_secret(value):
    """解密 DPAPI 字串；相容舊版明文直接回傳。解密失敗或毀損時回傳空字串。"""
    if not value or not isinstance(value, str):
        return ""
    if not value.startswith(_DPAPI_PREFIX):
        return value
    try:
        cipher = base64.b64decode(value[len(_DPAPI_PREFIX):], validate=True)
    except (ValueError, binascii.Error):
        return ""
    if not cipher:
        return ""
    buf = ctypes.create_string_buffer(cipher, len(cipher))
    in_blob = _DATA_BLOB(len(cipher), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    if not _crypt.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None,
                                     _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob)):
        return ""
    try:
        plain = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def fullscreen_active():
    """前景是否為全螢幕程式 (獨占全螢幕或無邊框視窗)。全螢幕看影片也算，同樣不該打擾。"""
    state = ctypes.c_int()
    if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0 and state.value == 3:
        return True                                     # 獨占全螢幕的 Direct3D 程式
    window = _user.GetForegroundWindow()
    if not window:
        return False
    name = ctypes.create_unicode_buffer(64)
    _user.GetClassNameW(window, name, 64)
    if name.value in ("Progman", "WorkerW", "Shell_TrayWnd", "XamlExplorerHostIslandWindow"):
        return False                                    # 桌面、工作列、Alt+Tab 畫面
    rect, info = wintypes.RECT(), _MonitorInfo(size=ctypes.sizeof(_MonitorInfo))
    _user.GetWindowRect(window, ctypes.byref(rect))
    _user.GetMonitorInfoW(_user.MonitorFromWindow(window, 2), ctypes.byref(info))
    screen = info.monitor
    return (rect.left <= screen.left and rect.top <= screen.top
            and rect.right >= screen.right and rect.bottom >= screen.bottom)


class GameMonitor:
    """離開全螢幕後要持續一段時間才算結束，避免 Alt+Tab 或讀取畫面時誤判。"""

    def __init__(self, detect=fullscreen_active, cooldown=30):
        self._detect, self._cooldown, self._last = detect, cooldown, None
        self._checked, self._lock = 0.0, threading.Lock()

    @property
    def playing(self):
        with self._lock:
            now = time.monotonic()
            if now - self._checked >= 2 or self._checked == 0:
                self._checked = now
                if self._detect():
                    self._last = now
            return self._last is not None and now - self._last <= self._cooldown


class RateLimiter:
    """所有下載共用的限速器。rate() 回傳每秒位元組上限，0 表示不限速。"""

    def __init__(self, rate):
        self._rate, self._next, self._lock = rate, 0.0, threading.Lock()
        self._last_rate = 0

    def wait(self, size, stop):
        rate = self._rate()
        if rate <= 0:
            return
        with self._lock:
            now = time.monotonic()
            if rate != self._last_rate:
                self._last_rate, self._next = rate, now
            self._next = max(self._next, now) + size / rate
            turn = self._next
        # 分段等待: 使用者中途關閉或調整限速時，不必等舊的排隊時間走完
        while (delay := turn - time.monotonic()) > 0 and self._rate() == rate:
            if stop.wait(min(delay, 0.5)):
                return


def lower_thread_priority():
    """背景模式: 同時降低這個執行緒的 CPU 與磁碟優先權。"""
    _kernel.SetThreadPriority(_kernel.GetCurrentThread(), 0x00010000)


def lower_own_priority():
    _kernel.SetPriorityClass(_kernel.GetCurrentProcess(), 0x00004000)       # BELOW_NORMAL


def lower_process_priority(handle):
    """讓 ffmpeg 只用閒置的 CPU，並把磁碟存取降為低優先。"""
    _kernel.SetPriorityClass(wintypes.HANDLE(handle), 0x00000040)           # IDLE
    level = ctypes.c_ulong(1)                                               # IoPriorityLow
    ctypes.windll.ntdll.NtSetInformationProcess(wintypes.HANDLE(handle), 33, ctypes.byref(level), 4)


def keep_awake(enabled):
    """只阻止系統睡眠，螢幕仍可照常關閉。必須固定由同一個執行緒呼叫。"""
    _kernel.SetThreadExecutionState(ctypes.c_uint(0x80000001 if enabled else 0x80000000))


def _start_command():
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}" --tray'
    folder = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    python = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "pythonw.exe")
    return f'"{python}" "{os.path.join(folder, "main.py")}" --tray'


def _split_command(command):
    try:
        parts = shlex.split(command or "", posix=False)
    except ValueError:
        return []
    return [part.strip('"') for part in parts if part.strip('"')]


def _commands_match(actual, expected):
    actual_parts = _split_command(actual)
    expected_parts = _split_command(expected)
    if not actual_parts or not expected_parts:
        return False
    if ("--tray" in (p.lower() for p in actual_parts)) != ("--tray" in (p.lower() for p in expected_parts)):
        return False
    actual_non_flags = [os.path.normcase(os.path.normpath(p)) for p in actual_parts if not p.startswith("--")]
    expected_non_flags = [os.path.normcase(os.path.normpath(p)) for p in expected_parts if not p.startswith("--")]
    return actual_non_flags == expected_non_flags


def _legacy_scheduled_task_exists():
    try:
        res = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return res.returncode == 0
    except OSError:
        return False


def _clear_legacy_scheduled_task(allow_elevate=False):
    if not _legacy_scheduled_task_exists():
        return True
    try:
        res = subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if res.returncode == 0:
            return True
    except OSError:
        pass
    if allow_elevate:
        try:
            ctypes.windll.shell32.ShellExecuteW(
                None, "runas", "schtasks.exe", f'/Delete /TN "{TASK_NAME}" /F', None, 0
            )
        except OSError:
            pass
    return not _legacy_scheduled_task_exists()


def autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value = winreg.QueryValueEx(key, RUN_NAME)[0]
            return _commands_match(value, _start_command())
    except OSError:
        return False


def set_autostart(enabled):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        try:
            winreg.DeleteValue(key, LEGACY_RUN_NAME)
        except FileNotFoundError:
            pass
        if enabled:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, _start_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass
    _clear_legacy_scheduled_task(allow_elevate=True)
