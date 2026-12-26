"""Windows 整合: 遊戲偵測、低優先權、防睡眠、限速與開機啟動。"""
import ctypes
import os
import subprocess
import sys
import tempfile
import threading
import time
import winreg
import xml.etree.ElementTree as ET
from ctypes import wintypes
from types import SimpleNamespace
from xml.sax.saxutils import escape as _xml_escape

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


def _decode_output(data):
    if not data:
        return ""
    if isinstance(data, str):
        return data
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in data:
        return data.decode("utf-16", errors="replace").lstrip("\ufeff")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("mbcs", errors="replace")


def _current_user_id():
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.CloseHandle.restype = wintypes.BOOL
    _kernel.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel.LocalFree.restype = ctypes.c_void_p

    class _SIDAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TokenUser(ctypes.Structure):
        _fields_ = [("User", _SIDAndAttributes)]

    token = wintypes.HANDLE()
    if advapi.OpenProcessToken(_kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        try:
            size = wintypes.DWORD(0)
            advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
            if size.value:
                buf = ctypes.create_string_buffer(size.value)
                if advapi.GetTokenInformation(token, 1, buf, size.value, ctypes.byref(size)):
                    user = _TokenUser.from_buffer(buf)
                    sid_str = wintypes.LPWSTR()
                    if advapi.ConvertSidToStringSidW(user.User.Sid, ctypes.byref(sid_str)):
                        try:
                            if sid_str.value:
                                return sid_str.value
                        finally:
                            _kernel.LocalFree(ctypes.cast(sid_str, ctypes.c_void_p))
        finally:
            _kernel.CloseHandle(token)

    domain = os.environ.get("USERDOMAIN", "")
    username = os.environ.get("USERNAME", "")
    return f"{domain}\\{username}" if domain and username else username


def _task_exec_parts():
    if getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.executable)
        return exe, "--tray", os.path.dirname(exe)
    folder = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pythonw = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "pythonw.exe")
    script = os.path.join(folder, "main.py")
    return pythonw, f'"{script}" --tray', folder


def _build_task_xml(user_id=None, exec_parts=None):
    user = _xml_escape(user_id if user_id is not None else _current_user_id())
    command, arguments, workdir = exec_parts if exec_parts is not None else _task_exec_parts()
    quoted_cmd = f'"{command}"' if " " in command and not (command.startswith('"') and command.endswith('"')) else command
    cmd_xml = _xml_escape(quoted_cmd)
    args_xml = _xml_escape(arguments)
    workdir_xml = _xml_escape(workdir)
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\r\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\r\n'
        '  <Triggers>\r\n'
        '    <LogonTrigger>\r\n'
        '      <Enabled>true</Enabled>\r\n'
        f'      <UserId>{user}</UserId>\r\n'
        '      <Delay>PT5S</Delay>\r\n'
        '    </LogonTrigger>\r\n'
        '  </Triggers>\r\n'
        '  <Principals>\r\n'
        '    <Principal id="Author">\r\n'
        f'      <UserId>{user}</UserId>\r\n'
        '      <LogonType>InteractiveToken</LogonType>\r\n'
        '      <RunLevel>HighestAvailable</RunLevel>\r\n'
        '    </Principal>\r\n'
        '  </Principals>\r\n'
        '  <Settings>\r\n'
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\r\n'
        '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\r\n'
        '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\r\n'
        '    <AllowHardTerminate>false</AllowHardTerminate>\r\n'
        '    <StartWhenAvailable>true</StartWhenAvailable>\r\n'
        '    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\r\n'
        '    <AllowStartOnDemand>true</AllowStartOnDemand>\r\n'
        '    <Enabled>true</Enabled>\r\n'
        '    <Hidden>false</Hidden>\r\n'
        '    <RunOnlyIfIdle>false</RunOnlyIfIdle>\r\n'
        '    <WakeToRun>false</WakeToRun>\r\n'
        '    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\r\n'
        '    <Priority>7</Priority>\r\n'
        '  </Settings>\r\n'
        '  <Actions Context="Author">\r\n'
        '    <Exec>\r\n'
        f'      <Command>{cmd_xml}</Command>\r\n'
        f'      <Arguments>{args_xml}</Arguments>\r\n'
        f'      <WorkingDirectory>{workdir_xml}</WorkingDirectory>\r\n'
        '    </Exec>\r\n'
        '  </Actions>\r\n'
        '</Task>\r\n'
    )


def _parse_task_exec(xml_text):
    text = (xml_text or "").lstrip("\ufeff").strip()
    if not text:
        return "", ""
    # Task Scheduler XML 宣告 UTF-16，ET.fromstring 解析 str 時須改為無衝突宣告或直接去除 encoding 屬性
    if text.startswith("<?xml"):
        end = text.find("?>")
        if end != -1:
            text = text[end + 2:].lstrip()
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return "", ""
    cmd = ""
    args = ""
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "Command" and not cmd:
            cmd = elem.text or ""
        elif tag == "Arguments" and not args:
            args = elem.text or ""
    return cmd, args


def _run_schtasks(*args):
    res = subprocess.run(
        ["schtasks", *args],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return SimpleNamespace(
        returncode=res.returncode,
        stdout=_decode_output(res.stdout),
        stderr=_decode_output(res.stderr),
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
        cmd, args = _parse_task_exec(res.stdout)
        if not cmd or "--tray" not in args:
            return False
        expected_cmd, _, workdir = _task_exec_parts()
        actual_norm = os.path.normcase(os.path.normpath(cmd.strip().strip('"')))
        expected_norm = os.path.normcase(os.path.normpath(expected_cmd))
        if actual_norm != expected_norm:
            return False
        if not getattr(sys, "frozen", False):
            script_norm = os.path.normcase(os.path.normpath(os.path.join(workdir, "main.py")))
            args_norm = os.path.normcase(args.replace("/", "\\"))
            return script_norm in args_norm
        return True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_NAME)[0] == _start_command()
    except OSError:
        return False


def set_autostart(enabled):
    if _use_scheduled_task():
        _clear_run_key()
        if enabled:
            if not _is_admin():
                raise OSError("需要系統管理員權限才能建立開機自動啟動排程，請以系統管理員身分執行 LiveKeeper。")
            xml_path = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-16", suffix=".xml", delete=False) as tmp:
                    tmp.write(_build_task_xml())
                    xml_path = tmp.name
                res = _run_schtasks("/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F")
            finally:
                if xml_path and os.path.exists(xml_path):
                    try:
                        os.unlink(xml_path)
                    except OSError:
                        pass
            if res.returncode != 0:
                raise OSError((res.stderr or res.stdout or "schtasks failed").strip())
            if not autostart_enabled():
                raise OSError("工作排程建立後驗證失敗，請確認系統權限。")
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
