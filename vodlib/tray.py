"""系統匣圖示與通知 (直接使用 Win32 API，不需額外套件)。"""
import ctypes
import os
import queue
import sys
import threading
import time
from ctypes import wintypes

from . import logs

_user = ctypes.WinDLL("user32", use_last_error=True)
_shell = ctypes.WinDLL("shell32", use_last_error=True)
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
WM_QUERYENDSESSION, WM_ENDSESSION = 0x0011, 0x0016
WM_TRAY, WM_NOTIFY_TEXT, WM_QUIT_TRAY = 0x8001, 0x8002, 0x8003
MENU = [(1, "open", "開啟視窗"), (2, "toggle", "暫停 / 恢復監看"), (3, "quit", "結束程式")]


class _WndClass(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("proc", WNDPROC), ("cls_extra", ctypes.c_int), ("wnd_extra", ctypes.c_int),
                ("instance", wintypes.HINSTANCE), ("icon", wintypes.HICON), ("cursor", wintypes.HANDLE),
                ("background", wintypes.HBRUSH), ("menu", wintypes.LPCWSTR), ("name", wintypes.LPCWSTR)]


class _IconData(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("window", wintypes.HWND), ("id", wintypes.UINT), ("flags", wintypes.UINT),
                ("message", wintypes.UINT), ("icon", wintypes.HICON), ("tip", wintypes.WCHAR * 128),
                ("state", wintypes.DWORD), ("state_mask", wintypes.DWORD), ("info", wintypes.WCHAR * 256),
                ("version", wintypes.UINT), ("title", wintypes.WCHAR * 64), ("info_flags", wintypes.DWORD),
                ("guid", ctypes.c_byte * 16), ("balloon", wintypes.HICON)]


_kernel.GetModuleHandleW.restype = wintypes.HMODULE
_kernel.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_user.DefWindowProcW.restype = LRESULT
_user.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user.CreateWindowExW.restype = wintypes.HWND
_user.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, *[ctypes.c_int] * 4,
                                  wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
_user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user.LoadIconW.restype = wintypes.HICON
_user.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPVOID]
_user.LoadImageW.restype = wintypes.HICON
_user.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
_user.CreatePopupMenu.restype = wintypes.HMENU
_user.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
_user.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, *[ctypes.c_int] * 3, wintypes.HWND, wintypes.LPVOID]
_user.DestroyMenu.argtypes = [wintypes.HMENU]
_user.SetForegroundWindow.argtypes = [wintypes.HWND]
_user.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
_user.RegisterWindowMessageW.restype = wintypes.UINT
_shell.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_IconData)]
_shell.ExtractIconW.restype = wintypes.HICON
_shell.ExtractIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT]


def _load_icon(instance):
    """優先載入 LiveKeeper 專屬圖示，失敗才退回系統圖示。"""
    if getattr(sys, "frozen", False):
        icon = _shell.ExtractIconW(instance, sys.executable, 0)
        if icon and icon > 1:
            return icon
    bases = [getattr(sys, "_MEIPASS", None), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]
    for base in bases:
        if not base:
            continue
        path = os.path.join(base, "ico", "TwitchVodRecorder.ico")
        if os.path.isfile(path):
            icon = _user.LoadImageW(None, path, 1, 0, 0, 0x00000010 | 0x00000040)
            if icon:
                return icon
    return _shell.ExtractIconW(instance, r"C:\Windows\System32\imageres.dll", 18) or _user.LoadIconW(None, 32512)


class Tray:
    """在自己的執行緒執行。使用者操作放進 events 佇列: open / toggle / quit / endsession。"""

    _ADD_RETRIES = 5
    _ADD_RETRY_DELAY = 1.0

    def __init__(self, tip, on_endsession=None):
        self.events = queue.Queue()
        self._messages = queue.Queue()
        self._tip, self._window = tip, None
        self._on_endsession = on_endsession
        self._endsession_called = False
        self.visible = False
        self._taskbar_created = 0
        self._closing = threading.Event()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(max(5.0, self._ADD_RETRIES * self._ADD_RETRY_DELAY + 2.0))

    def set_tip(self, tip):
        if tip != self._tip:
            self._tip = tip
            self._post(None)

    def notify(self, title, text):
        self._post((title, text))

    def close(self):
        self._closing.set()
        if self._window:
            _user.PostMessageW(self._window, WM_QUIT_TRAY, 0, 0)
            self._thread.join(2)

    def _post(self, message):
        self._messages.put(message)
        if self._window:
            _user.PostMessageW(self._window, WM_NOTIFY_TEXT, 0, 0)

    def _data(self, flags):
        data = _IconData(size=ctypes.sizeof(_IconData), window=self._window, id=1, flags=flags, message=WM_TRAY, icon=self._icon)
        data.tip = self._tip[:127]
        return data

    def _run(self):
        instance = _kernel.GetModuleHandleW(None)
        self._proc = WNDPROC(self._handle)              # 必須保留參照，否則會被回收而當機
        cls = _WndClass(proc=self._proc, instance=instance, name="TwitchVodTray")
        _user.RegisterClassW(ctypes.byref(cls))
        self._taskbar_created = _user.RegisterWindowMessageW("TaskbarCreated")
        self._icon = _load_icon(instance)
        self._window = _user.CreateWindowExW(0, "TwitchVodTray", "", 0, 0, 0, 0, 0, None, None, instance, None)
        added = False
        for attempt in range(self._ADD_RETRIES):
            added = bool(_shell.Shell_NotifyIconW(0, ctypes.byref(self._data(7))))
            if added or self._closing.is_set():
                break
            if attempt + 1 < self._ADD_RETRIES:
                self._closing.wait(self._ADD_RETRY_DELAY)
        self.visible = added
        self._ready.set()
        message = wintypes.MSG()
        while _user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            _user.TranslateMessage(ctypes.byref(message))
            _user.DispatchMessageW(ctypes.byref(message))

    def _handle(self, window, message, wparam, lparam):
        if message == WM_QUERYENDSESSION:
            return 1
        if message == WM_ENDSESSION:
            if wparam != 0:
                self.events.put("endsession")
                if self._on_endsession and not self._endsession_called:
                    self._endsession_called = True
                    try:
                        self._on_endsession()
                    except Exception:
                        logs.get_logger("livekeeper.tray").exception("on_endsession callback failed")
            return 0
        if message == WM_TRAY:
            if lparam & 0xFFFF == 0x0202:               # 左鍵放開
                self.events.put("open")
            elif lparam & 0xFFFF == 0x0205:             # 右鍵放開
                self._show_menu(window)
            return 0
        if message == WM_NOTIFY_TEXT:
            while not self._messages.empty():
                item = self._messages.get()
                data = self._data(4 | (0x10 if item else 0))
                if item:
                    data.title, data.info, data.info_flags = item[0][:63], item[1][:255], 0x11    # 資訊圖示、不出聲
                _shell.Shell_NotifyIconW(1, ctypes.byref(data))
            return 0
        if self._taskbar_created and message == self._taskbar_created:            # 檔案總管重啟後要重新加入圖示
            self.visible = bool(_shell.Shell_NotifyIconW(0, ctypes.byref(self._data(7))))
            return 0
        if message == WM_QUIT_TRAY:
            _shell.Shell_NotifyIconW(2, ctypes.byref(self._data(0)))
            _user.PostQuitMessage(0)
            return 0
        return _user.DefWindowProcW(window, message, wparam, lparam)

    def _show_menu(self, window):
        menu = _user.CreatePopupMenu()
        for number, _, label in MENU:
            _user.AppendMenuW(menu, 0, number, label)
        point = wintypes.POINT()
        _user.GetCursorPos(ctypes.byref(point))
        _user.SetForegroundWindow(window)               # 否則點選單外面時選單不會消失
        chosen = _user.TrackPopupMenu(menu, 0x0102, point.x, point.y, 0, window, None)
        _user.DestroyMenu(menu)
        for number, event, _ in MENU:
            if number == chosen:
                self.events.put(event)
