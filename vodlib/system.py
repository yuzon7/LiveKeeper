"""Windows 整合: 遊戲偵測、低優先權、防睡眠、限速與開機啟動。"""
import ctypes
import os
import subprocess
import sys
import threading
import time
import winreg
from ctypes import wintypes

_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_user = ctypes.WinDLL("user32", use_last_error=True)
_kernel.GetCurrentThread.restype = wintypes.HANDLE
_kernel.GetCurrentProcess.restype = wintypes.HANDLE
_kernel.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
_kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_user.GetForegroundWindow.restype = wintypes.HWND
_user.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
_user.MonitorFromWindow.restype = wintypes.HMONITOR
_user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "TwitchVodRecorder"
TASK_NAME = "LiveKeeper"


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT), ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


_user.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MonitorInfo)]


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
        return f'"{sys.executable}" --tray'
    folder = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    python = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return f'"{python}" "{os.path.join(folder, "main.py")}" --tray'


def _is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def _use_scheduled_task():
    return getattr(sys, "frozen", False) or _is_admin()


def _run_schtasks(*args):
    return subprocess.run(
        ["schtasks", *args],
        capture_output=True,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _clear_run_key():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_NAME)
    except OSError:
        pass


def autostart_enabled():
    if _use_scheduled_task():
        res = _run_schtasks("/Query", "/TN", TASK_NAME, "/XML")
        if res.returncode != 0:
            return False
        xml = res.stdout or ""
        target = sys.executable if getattr(sys, "frozen", False) else os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")
        return "--tray" in xml and target.lower() in xml.lower()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_NAME)[0] == _start_command()
    except OSError:
        return False


def set_autostart(enabled):
    if _use_scheduled_task():
        _clear_run_key()
        if enabled:
            res = _run_schtasks("/Create", "/TN", TASK_NAME, "/TR", _start_command(), "/SC", "ONLOGON", "/RL", "HIGHEST", "/F")
            if res.returncode != 0:
                raise OSError((res.stderr or res.stdout or "schtasks failed").strip())
        else:
            res = _run_schtasks("/Delete", "/TN", TASK_NAME, "/F")
            if res.returncode != 0 and autostart_enabled():
                raise OSError((res.stderr or res.stdout or "schtasks failed").strip())
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, _start_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass
