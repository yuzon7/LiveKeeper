"""圖形介面。只在主執行緒操作 Tk；背景任務的狀態以定時輪詢取得。"""
import ctypes
import os
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from ctypes import wintypes
from datetime import datetime, timezone
from tkinter import filedialog, font, messagebox, ttk

from . import __version__
from . import jobs as J
from . import playlist as pl
from . import system, theme
from .twitch import identify
from .tray import Tray

TITLE = f"LiveKeeper v{__version__}"
STATE_TEXT = {J.WAITING: "排隊中", J.ANALYZING: "分析中", J.CONFIRM: "等待確認", J.PACKAGING: "封裝中",
              J.PAUSED: "已暫停", J.DONE: "完成", J.ERROR: "失敗"}
LIMIT_MODES = {"玩遊戲時自動": "game", "手動 (一直限速)": "manual", "關閉": "off"}
CHECK = {True: "☑", False: "☐"}

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetParent.argtypes = [wintypes.HWND]
_user32.GetParent.restype = wintypes.HWND
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int
_user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
_user32.LoadImageW.restype = wintypes.HICON
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.DestroyIcon.argtypes = [wintypes.HICON]
_user32.DestroyIcon.restype = wintypes.BOOL
_set_class_long = getattr(_user32, "SetClassLongPtrW", _user32.SetClassLongW)
_set_class_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
_set_class_long.restype = ctypes.c_ssize_t

WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
GCLP_HICON = -14
GCLP_HICONSM = -34
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040


def _find_icon_path():
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "ico", "TwitchVodRecorder.ico"))
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "_internal", "ico", "TwitchVodRecorder.ico"))
        candidates.append(os.path.join(exe_dir, "ico", "TwitchVodRecorder.ico"))
    candidates.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ico", "TwitchVodRecorder.ico"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _load_window_icons(ico_path):
    if not ico_path or not os.path.isfile(ico_path):
        return (None, None)
    cx_big = _user32.GetSystemMetrics(11) or 32   # SM_CXICON
    cy_big = _user32.GetSystemMetrics(12) or 32   # SM_CYICON
    cx_sm = _user32.GetSystemMetrics(49) or 16    # SM_CXSMICON
    cy_sm = _user32.GetSystemMetrics(50) or 16    # SM_CYSMICON
    big = _user32.LoadImageW(None, ico_path, IMAGE_ICON, cx_big, cy_big, LR_LOADFROMFILE)
    if not big:
        big = _user32.LoadImageW(None, ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
    small = _user32.LoadImageW(None, ico_path, IMAGE_ICON, cx_sm, cy_sm, LR_LOADFROMFILE)
    return (big or None, small or None)


def _apply_win32_icon(window, big_icon, small_icon):
    if not big_icon and not small_icon:
        return
    try:
        window.update_idletasks()
        wid = window.winfo_id()
    except tk.TclError:
        return
    hwnd = _user32.GetParent(wid) or wid
    if big_icon:
        _user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, big_icon)
        _set_class_long(hwnd, GCLP_HICON, big_icon)
    if small_icon:
        _user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small_icon)
        _set_class_long(hwnd, GCLP_HICONSM, small_icon)


def clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def size_text(value):
    return f"{value / 1024 ** 3:.2f} GB" if value >= 1024 ** 3 else f"{value / 1024 ** 2:.1f} MB"


def eta_text(seconds):
    if seconds < 0:
        return "計算中"
    seconds = int(seconds)
    return f"{seconds // 3600}時{seconds // 60 % 60:02}分" if seconds >= 3600 else f"{seconds // 60}分{seconds % 60:02}秒"


def bar(percent):
    filled = int(min(100, percent) / 10)
    return "■" * filled + "□" * (10 - filled) + f" {percent:5.1f}%"


def ranges_text(segments, limit=12):
    ranges = pl.time_ranges(segments)
    lines = ["　".join(f"{clock(a)}-{clock(b)}" for a, b in ranges[i:min(i + 3, limit)]) for i in range(0, min(len(ranges), limit), 3)]
    if len(ranges) > limit:
        lines.append(f"…另有 {len(ranges) - limit} 個區間")
    return "\n".join(lines)


def report_text(job, save_dir, target=""):
    """下載前的確認資訊與消音修復報告。回傳 [(文字, 樣式)]。"""
    report, playlist = job.report, job.playlist
    out = []

    def add(text, tag=""):
        out.append((text + "\n", tag))

    if target:
        add(f"存放資料夾　　{target}")
    if playlist.quality:
        add(f"畫質　　　　　{playlist.quality}")
    add(f"影片總時長　　{clock(playlist.seconds)}")
    add(f"預估檔案大小　{size_text(report.bytes) if report.bytes else '未知'}")
    add(f"總片段數量　　{report.total}")
    try:
        free = shutil.disk_usage(os.path.splitdrive(os.path.abspath(save_dir))[0] + "\\").free
        add(f"儲存磁碟剩餘　{size_text(free)}", "" if free > report.bytes else "bad")
        if free <= report.bytes:
            add("磁碟空間不足，封裝會失敗", "bad")
    except OSError:
        add(f"儲存位置 {save_dir} 目前無法使用", "bad")
    if not playlist.ended:
        add("\n正在直播: 會從開台第一秒抓起，並持續錄到關台。", "good")
    add("\n── 消音修復報告 ──", "head")
    if not report.marked and not report.locked:
        add("沒有任何消音片段", "good")
    else:
        add(f"清單標記消音　{report.marked} 片")
        add(f"成功找回原音　{report.recovered} 片 ({report.percent:.1f}%)", "good")
        add(f"確定無法還原　{len(report.locked)} 片 (將使用消音版)", "bad" if report.locked else "good")
        if report.locked:
            add(ranges_text(report.locked), "bad")
            add("這些片段的原音已被 Twitch 鎖住。下次用「開台自動錄製」，在關台前就抓下來即可避免。", "hint")
    if report.unknown:
        add(f"{report.unknown} 片因逾時無法確認，下載時會再試", "hint")
    if report.missing:
        add(f"{len(report.missing)} 片連消音版都不存在，影片會略過這些時段:", "bad")
        add(ranges_text(report.missing), "bad")
    return out


class ConfirmDialog(tk.Toplevel):
    def __init__(self, app, job):
        super().__init__(app.root)
        self.app, self.job = app, job
        self.title("確認下載")
        self.transient(app.root)
        self.resizable(False, False)
        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="檔名").pack(anchor="w")
        self.name = tk.StringVar(value=job.name)
        entry = ttk.Entry(body, textvariable=self.name, width=70)
        entry.pack(fill="x", pady=(2, 10))
        entry.select_range(0, "end")
        entry.focus_set()
        lines = report_text(job, app.manager.settings.save_dir, app.manager.output_dir(job))
        height = min(24, sum(text.count("\n") for text, _ in lines) + 2)
        view = tk.Text(body, width=78, height=height, relief="flat", wrap="word", font=app.fonts["body"], padx=8, pady=8)
        theme.paint_text(view, app.colors, app.fonts)
        theme.paint_window(self, app.colors)
        for text, tag in lines:
            view.insert("end", text, tag)
        view.configure(state="disabled")
        view.pack(fill="both", expand=True)
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text="開始下載", command=self.start).pack(side="right")
        ttk.Button(buttons, text="取消", command=self.cancel).pack(side="right", padx=8)
        if len(app.waiting_confirm()) > 1:
            ttk.Button(buttons, text="全部開始 (使用預設檔名)", command=self.start_all).pack(side="left")
        self.bind("<Return>", lambda _: self.start())
        self.bind("<Escape>", lambda _: self.cancel())
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        app._apply_icon(self)

    def start(self):
        self.app.manager.confirm(self.job, self.name.get())
        self.close()

    def start_all(self):
        self.app.manager.confirm(self.job, self.name.get())
        for job in self.app.waiting_confirm():
            self.app.manager.confirm(job, job.name)
        self.close()

    def cancel(self):
        self.app.manager.discard(self.job)
        self.close()

    def close(self):
        self.app.dialog = None
        self.destroy()


class AuthDialog(tk.Toplevel):
    """選填的 Twitch auth-token 設定視窗，用於合法存取自己有訂閱權限的 VOD。"""

    CONSOLE_CMD = 'copy(document.cookie.match(/(?:^|; )auth-token=([^;]+)/)?.[1] || "尚未登入或找不到 auth-token")'

    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("Twitch 帳號授權（選填）")
        self.transient(app.root)
        self.resizable(False, False)
        self.grab_set()
        theme.paint_window(self, app.colors)
        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)

        ttk.Label(
            body,
            text="僅用於透過 Twitch 官方 API 存取您已訂閱頻道的 VOD（公開直播與公開 VOD 免填）。",
            wraplength=int(520 * app.scale),
            justify="left",
        ).pack(anchor="w")

        guide = ttk.Frame(body)
        guide.pack(fill="x", pady=(10, 6))
        ttk.Button(guide, text="1. 開啟 Twitch", command=self.open_twitch).pack(side="left")
        ttk.Button(guide, text="2. 複製指令", command=self.copy_console_cmd).pack(side="left", padx=(6, 0))
        ttk.Button(guide, text="3. 從剪貼簿貼上", command=self.paste_token).pack(side="left", padx=(6, 0))

        ttk.Label(
            body,
            style="Hint.TLabel",
            text="快速步驟：① 開啟 Twitch 並確認已登入 → ② 點「複製指令」，在瀏覽器按 F12 切到 Console（若瀏覽器阻擋貼上，請先輸入 allow pasting 或「允許貼上」並按 Enter）→ ③ 貼上指令按 Enter 後，回來點「從剪貼簿貼上」並按「驗證並儲存」。",
            wraplength=int(520 * app.scale),
            justify="left",
        ).pack(anchor="w", pady=(2, 2))
        ttk.Label(
            body,
            style="Hint.TLabel",
            text="（也支援手動查詢：F12 → Application / 儲存空間 → Cookies → auth-token。權杖僅存於本機 settings.json，只傳送至 Twitch 官方 API，請勿分享給他人。）",
            wraplength=int(520 * app.scale),
            justify="left",
        ).pack(anchor="w", pady=(0, 10))

        ttk.Label(body, text="auth-token").pack(anchor="w")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(4, 8))
        self.token = tk.StringVar(value=app.settings.auth_token)
        self.entry = ttk.Entry(row, textvariable=self.token, width=52, show="•")
        self.entry.pack(side="left", fill="x", expand=True)
        self.show_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="顯示", variable=self.show_var, command=self._toggle_show).pack(side="left", padx=(8, 0))
        self.entry.focus_set()

        self.status = ttk.Label(body, text="", style="Hint.TLabel", wraplength=int(520 * app.scale), justify="left")
        self.status.pack(anchor="w", pady=(0, 10))

        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        self.clear_btn = ttk.Button(buttons, text="清除授權", command=self.clear)
        self.clear_btn.pack(side="left")
        self.save_btn = ttk.Button(buttons, text="驗證並儲存", command=self.save)
        self.save_btn.pack(side="right")
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="right", padx=(0, 8))

        self.bind("<Return>", lambda _: self.save())
        self.bind("<Escape>", lambda _: self.destroy())
        app._apply_icon(self)

    @staticmethod
    def _extract_token(text):
        """從純文字、OAuth 前綴或整串 Cookie 中自動擷取 auth-token。"""
        raw = (text or "").strip().strip("\"'")
        match = re.search(r"auth-token\s*=\s*([^;\s\"']+)", raw, re.I)
        if match:
            raw = match[1].strip()
        if raw.lower().startswith("oauth "):
            raw = raw[6:].strip()
        return raw.rstrip(";").strip("\"'")

    def open_twitch(self):
        webbrowser.open("https://www.twitch.tv")
        self.status.configure(text="已開啟 Twitch，確認登入後可按「2. 複製指令」。")

    def copy_console_cmd(self):
        self.clipboard_clear()
        self.clipboard_append(self.CONSOLE_CMD)
        self.update_idletasks()
        self.status.configure(text="已複製指令！在 Twitch 按 F12 → Console 貼上按 Enter；若出現警告擋貼上，請先輸入 allow pasting（或「允許貼上」）按 Enter 後再貼上。")

    def paste_token(self):
        try:
            content = self.clipboard_get()
        except tk.TclError:
            self.status.configure(text="剪貼簿是空的，請先在瀏覽器複製 auth-token。")
            return
        extracted = self._extract_token(content)
        if not extracted or "尚未登入" in extracted or "document.cookie" in extracted:
            self.status.configure(text="剪貼簿內容不是有效的 auth-token，請確認已在瀏覽器登入 Twitch。")
            return
        self.token.set(extracted)
        self.status.configure(text="已自動填入 auth-token，請按「驗證並儲存」。")

    def _toggle_show(self):
        self.entry.configure(show="" if self.show_var.get() else "•")

    def _set_busy(self, busy):
        state = "disabled" if busy else "normal"
        self.save_btn.configure(state=state)
        self.clear_btn.configure(state=state)
        self.entry.configure(state=state)

    def clear(self):
        self.app.settings.auth_token = ""
        self.app.settings.save()
        self.app.update_auth_label()
        self.app.manager.on_auth_changed()
        self.destroy()

    def save(self):
        raw = self._extract_token(self.token.get())
        if not raw:
            self.clear()
            return
        self.token.set(raw)
        self._set_busy(True)
        self.status.configure(text="正在向 Twitch 驗證 auth-token…")

        def worker():
            try:
                user = self.app.manager.twitch.whoami(raw)
                err = ""
            except Exception as error:
                user = None
                err = f"驗證失敗: {error}"

            def done():
                if not self.winfo_exists():
                    return
                self._set_busy(False)
                if user:
                    login, name = user
                    self.app.settings.auth_token = raw
                    self.app.settings.save()
                    self.app.update_auth_label()
                    self.app.manager.on_auth_changed()
                    label = name if name.lower() == login else f"{name} ({login})"
                    messagebox.showinfo(TITLE, f"授權成功！\n已登入帳號：{label}", parent=self)
                    self.destroy()
                else:
                    self.status.configure(text=err or "auth-token 無效或已過期，請重新複製後再試。")

            self.after(0, done)

        threading.Thread(target=worker, daemon=True).start()


class App:
    def __init__(self, manager, hidden=False):
        self.manager, self.settings = manager, manager.settings
        self.dialog, self.awake, self.hidden, self.told_hidden = None, False, False, False
        self._auth_prompted = set()
        self.quitting = False
        self.root = tk.Tk()
        self.root.title(TITLE)
        self._icon_path = _find_icon_path()
        self._win_icons = (None, None)
        self._apply_icon()
        scale = self.root.winfo_fpixels("1i") / 96
        self.scale = scale
        self.root.geometry(f"{int(1020 * scale)}x{int(720 * scale)}")
        self.root.minsize(int(820 * scale), int(560 * scale))
        self.fonts = {"body": font.Font(family="Microsoft JhengHei UI", size=10),
                      "head": font.Font(family="Microsoft JhengHei UI", size=11, weight="bold")}
        self._build()
        self.apply_theme()
        self._apply_icon(self.root)
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.root.bind("<KeyPress-q>", self._quit_key)
        self.root.bind("<KeyPress-Q>", self._quit_key)
        self.tray = Tray(TITLE)
        if hidden and self.tray.visible:
            self.hide()
        self.refresh_streamers()
        self.tick()

    def apply_theme(self):
        """套用外觀，包含已經開著的視窗。"""
        self.colors = theme.apply(self.theme.get(), self.fonts, self.scale)
        pending = [self.root]
        while pending:
            widget = pending.pop()
            pending += widget.winfo_children()
            if isinstance(widget, (tk.Tk, tk.Toplevel)):
                theme.paint_window(widget, self.colors)
            elif isinstance(widget, tk.Text):
                theme.paint_text(widget, self.colors, self.fonts)
            elif isinstance(widget, ttk.Combobox):
                theme.paint_combobox(widget, self.colors)

    def change_theme(self):
        self.settings.theme = theme.THEMES[self.theme.get()]["name"]
        self.settings.save()
        self.apply_theme()

    # ---- 版面 ----
    def _table(self, parent, columns, height, selectmode="browse"):
        holder = ttk.Frame(parent)
        tree = ttk.Treeview(holder, columns=[c[0] for c in columns], show="headings", height=height, selectmode=selectmode)
        for key, title, width, anchor, stretch in columns:
            tree.heading(key, text=title, anchor=anchor)
            tree.column(key, width=int(width * self.scale), anchor=anchor, stretch=stretch)
        scroll = ttk.Scrollbar(holder, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        return holder, tree

    def _build(self):
        main = ttk.Frame(self.root, padding=14)
        main.pack(fill="both", expand=True)

        head = ttk.Frame(main)
        head.pack(fill="x")
        ttk.Label(head, text="直播主", style="Head.TLabel").pack(side="left")
        self.watching = tk.BooleanVar(value=self.settings.watching)
        ttk.Checkbutton(head, text="自動監看", variable=self.watching, command=self.toggle_watching).pack(side="left", padx=14)
        self.new_streamer = tk.StringVar()
        ttk.Button(head, text="移除選取", command=self.remove_streamer).pack(side="right")
        ttk.Button(head, text="↓", width=3, command=lambda: self.move_streamer(1)).pack(side="right", padx=(2, 4))
        ttk.Button(head, text="↑", width=3, command=lambda: self.move_streamer(-1)).pack(side="right", padx=(4, 0))
        ttk.Button(head, text="新增", command=self.add_streamer).pack(side="right", padx=(6, 2))
        self.streamer_entry = ttk.Entry(head, textvariable=self.new_streamer, width=28)
        self.streamer_entry.pack(side="right")
        self.streamer_entry.bind("<Return>", self._submit_streamer)
        self.streamer_entry.bind("<KeyRelease>", self._on_streamer_key)
        self.streamer_entry.bind("<Down>", self._suggest_move)
        self.streamer_entry.bind("<Up>", self._suggest_move)
        self.streamer_entry.bind("<Escape>", lambda _: self._hide_suggest())
        self.streamer_entry.bind("<FocusOut>", lambda _: self.root.after(150, self._hide_suggest))
        self._suggest_after = None
        self._suggest_seq = 0
        self._suggest_items = []
        self._suggest_rows = []
        self._suggest_index = -1
        self._suggest_win = None
        self._suggest_result = None
        self._avatar_cache = {}          # avatar_url -> PNG bytes
        self._avatar_photos = []         # 保留 PhotoImage 參照避免被 GC 回收
        ttk.Label(head, text="頻道帳號或網址").pack(side="right", padx=6)
        holder, self.streamers = self._table(main, [
            ("name", "直播主", 300, "w", True), ("status", "狀態", 230, "w", True),
            ("record", "開台自動錄製", 130, "center", False), ("vod", "自動抓 VOD", 130, "center", False)], 6)
        holder.pack(fill="x", pady=(6, 2))
        self.streamers.bind("<Button-1>", self._toggle_cell)
        self.streamers.bind("<ButtonPress-1>", self._streamer_drag_start, add="+")
        self.streamers.bind("<B1-Motion>", self._streamer_drag_motion)
        self.streamers.bind("<ButtonRelease-1>", self._streamer_drag_end)
        self.streamers.bind("<Alt-Up>", lambda _: self.move_streamer(-1))
        self.streamers.bind("<Alt-Down>", lambda _: self.move_streamer(1))
        self._streamer_drag = None
        ttk.Label(main, style="Hint.TLabel", text="點方框即可勾選。想保住原音請勾「開台自動錄製」；"
                  "「自動抓 VOD」只抓勾選之後結束的直播，部分片段可能已被消音。").pack(anchor="w")

        ttk.Label(main, text="貼上網址下載", style="Head.TLabel").pack(anchor="w", pady=(14, 4))
        row = ttk.Frame(main)
        row.pack(fill="x")
        self.urls = tk.Text(row, height=2, font=self.fonts["body"], wrap="char", undo=True, relief="flat", highlightthickness=1)
        self.urls.pack(side="left", fill="x", expand=True)
        self.urls.bind("<Return>", self._submit_urls)
        ttk.Button(row, text="加入下載", command=self.add_urls).pack(side="left", padx=(8, 0), fill="y")
        ttk.Label(main, style="Hint.TLabel",
                  text="可用 .m3u8、twitch.tv/videos/編號、twitch.tv/頻道。可一次貼上多個，每行一個。").pack(anchor="w")

        ttk.Label(main, text="任務", style="Head.TLabel").pack(anchor="w", pady=(14, 4))
        footer = ttk.Frame(main)
        footer.pack(side="bottom", fill="x", pady=(6, 0))
        storage = ttk.Frame(main)
        storage.pack(side="bottom", fill="x", pady=(8, 0))
        save_row = ttk.Frame(storage)
        save_row.pack(fill="x")
        ttk.Button(save_row, text="儲存位置…", width=10, command=self.choose_folder).pack(side="left")
        self.by_channel = tk.BooleanVar(value=self.settings.by_channel)
        ttk.Checkbutton(save_row, text="依實況主名稱分資料夾", variable=self.by_channel, command=self.toggle_by_channel).pack(side="right")
        self.folder_label = ttk.Label(save_row, text=self.settings.save_dir)
        self.folder_label.pack(side="left", padx=(8, 0))
        temp_row = ttk.Frame(storage)
        temp_row.pack(fill="x", pady=(5, 0))
        ttk.Button(temp_row, text="暫存位置…", width=10, command=self.choose_temp_folder).pack(side="left")
        self.temp_label = ttk.Label(temp_row, text=self.settings.temp_dir or "自動（優先選擇 SSD）", style="Hint.TLabel")
        self.temp_label.pack(side="left", padx=(8, 6))
        self.temp_reset_btn = ttk.Button(temp_row, text="重設自動", command=self.reset_temp_folder,
                                         state="normal" if self.settings.temp_dir else "disabled")
        self.temp_reset_btn.pack(side="left")
        ttk.Button(temp_row, text="帳號授權…", width=10, command=self.open_auth_dialog).pack(side="right")
        self.auth_label = ttk.Label(temp_row, text="", style="Hint.TLabel")
        self.auth_label.pack(side="right", padx=(0, 8))
        self.update_auth_label()
        ttk.Separator(main, orient="horizontal").pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Label(footer, text="外觀").pack(side="left", padx=(0, 6))
        self.theme = tk.StringVar(value=theme.label_for(self.settings.theme))
        box = ttk.Combobox(footer, textvariable=self.theme, values=list(theme.THEMES), state="readonly", width=11)
        box.pack(side="left")
        box.bind("<<ComboboxSelected>>", lambda _: (box.selection_clear(), self.change_theme()))
        ttk.Button(footer, text="回報問題", command=self.open_feedback).pack(side="left", padx=(10, 0))
        self.autostart = tk.BooleanVar(value=system.autostart_enabled())
        ttk.Checkbutton(footer, text="開機時在背景啟動", variable=self.autostart, command=self.toggle_autostart).pack(side="right")
        self.limit = tk.StringVar(value=f"{self.settings.limit_mb:g}")
        self.limit_mode = tk.StringVar(value=next((k for k, v in LIMIT_MODES.items() if v == self.settings.limit_mode), "玩遊戲時自動"))
        ttk.Label(footer, text="MB/s").pack(side="right", padx=(4, 18))
        self.limit_box = ttk.Spinbox(footer, textvariable=self.limit, from_=1, to=200, increment=1, width=6, command=self.save_limit)
        self.limit_box.pack(side="right")
        self.limit_box.bind("<FocusOut>", lambda _: self.save_limit())
        self.limit_box.bind("<Return>", lambda _: self.save_limit())
        ttk.Label(footer, text="上限").pack(side="right", padx=(10, 4))
        modes = ttk.Combobox(footer, textvariable=self.limit_mode, values=list(LIMIT_MODES), state="readonly", width=15)
        modes.pack(side="right")
        modes.bind("<<ComboboxSelected>>", lambda _: (modes.selection_clear(), self.save_limit()))
        ttk.Label(footer, text="限速").pack(side="right", padx=4)
        self.limit_box.configure(state="disabled" if self.settings.limit_mode == "off" else "normal")

        self.message = ttk.Label(main, text="", style="Hint.TLabel", wraplength=int(960 * self.scale), justify="left")
        self.message.pack(side="bottom", fill="x", pady=(6, 0))
        buttons = ttk.Frame(main)
        buttons.pack(side="bottom", fill="x", pady=(8, 0))
        self.buttons = {}
        for key, text, command in (("stop", "停止 (Q)", self.stop_job), ("resume", "繼續", self.resume_job),
                                   ("keep", "保留並合併", self.keep_job), ("discard", "刪除", self.discard_job),
                                   ("up", "↑", lambda: self.move_job(-1)), ("down", "↓", lambda: self.move_job(1)),
                                   ("open", "開啟資料夾", self.open_job), ("report", "修復報告", self.show_report)):
            self.buttons[key] = ttk.Button(buttons, text=text, command=command, state="disabled",
                                           width=3 if key in ("up", "down") else 0)
            self.buttons[key].pack(side="left", padx=(0, 4))
        ttk.Button(buttons, text="清除已完成", command=self.clear_done).pack(side="right")
        holder, self.tasks = self._table(main, [
            ("name", "名稱", 330, "w", True), ("state", "狀態", 110, "w", False), ("progress", "進度", 200, "w", False),
            ("size", "已下載", 90, "e", False), ("speed", "速度", 90, "e", False), ("eta", "剩餘", 90, "e", False)], 7,
            selectmode="extended")
        holder.pack(fill="both", expand=True)
        self.tasks.bind("<<TreeviewSelect>>", lambda _: self.update_buttons())
        self.tasks.bind("<Double-1>", lambda _: self.open_job())
        self.tasks.bind("<ButtonPress-1>", self._box_start)
        self.tasks.bind("<B1-Motion>", self._box_drag)
        self.tasks.bind("<ButtonRelease-1>", self._box_end)
        self.tasks.bind("<Alt-Up>", lambda _: self.move_job(-1))
        self.tasks.bind("<Alt-Down>", lambda _: self.move_job(1))
        self._box_state = None
        self._box_edges = [tk.Frame(self.tasks, bd=0, highlightthickness=0) for _ in range(4)]

    # ---- 直播主 ----
    def refresh_streamers(self):
        wanted = {s.login: s for s in self.settings.streamers}
        for login in self.streamers.get_children():
            if login not in wanted:
                self.streamers.delete(login)
        for index, (login, s) in enumerate(wanted.items()):
            label = s.name if s.name.lower() == login or not s.name else f"{s.name} ({login})"
            status = self.manager.status.get(login, "查詢中…" if self.settings.watching else "未監看")
            values = (label or login, status, CHECK[s.record], CHECK[s.vod])
            if not self.streamers.exists(login):
                self.streamers.insert("", index, iid=login, values=values)
            else:
                if tuple(map(str, self.streamers.item(login, "values"))) != values:
                    self.streamers.item(login, values=values)
                if self.streamers.index(login) != index:
                    self.streamers.move(login, "", index)

    def _toggle_cell(self, event):
        login, column = self.streamers.identify_row(event.y), self.streamers.identify_column(event.x)
        streamer = next((s for s in self.settings.streamers if s.login == login), None)
        if not streamer or column not in ("#3", "#4"):
            return
        if column == "#3":
            streamer.record = not streamer.record
            if streamer.record:
                self.manager.forget_live(login)
        else:
            streamer.vod = not streamer.vod
            streamer.since = datetime.now(timezone.utc).isoformat() if streamer.vod else ""
        self.settings.save()
        self.refresh_streamers()
        self.manager.poll_soon()

    def move_streamer(self, delta):
        chosen = self.streamers.selection()
        if not chosen or delta not in (-1, 1):
            return
        login = chosen[0]
        items = self.settings.streamers
        idx = next((i for i, s in enumerate(items) if s.login == login), -1)
        other = idx + delta
        if idx < 0 or not 0 <= other < len(items):
            return
        items[idx], items[other] = items[other], items[idx]
        self.settings.save()
        self.refresh_streamers()

    def _streamer_drag_start(self, event):
        if self.streamers.identify_region(event.x, event.y) == "heading":
            self._streamer_drag = None
            return
        column = self.streamers.identify_column(event.x)
        row = self.streamers.identify_row(event.y)
        if not row or column in ("#3", "#4"):
            self._streamer_drag = None
            return
        self._streamer_drag = (row, event.y, False)

    def _streamer_drag_motion(self, event):
        if not self._streamer_drag:
            return
        login, y0, dragging = self._streamer_drag
        if not dragging and abs(event.y - y0) < 6:
            return
        self._streamer_drag = (login, y0, True)
        target = self.streamers.identify_row(event.y)
        if not target or target == login:
            return
        items = self.settings.streamers
        src = next((i for i, s in enumerate(items) if s.login == login), -1)
        dst = next((i for i, s in enumerate(items) if s.login == target), -1)
        if src >= 0 and dst >= 0 and src != dst:
            item = items.pop(src)
            items.insert(dst, item)
            self.settings.save()
            self.refresh_streamers()
            self.streamers.selection_set(login)

    def _streamer_drag_end(self, _event):
        self._streamer_drag = None

    def _on_streamer_key(self, event):
        if event.keysym in ("Up", "Down", "Return", "Escape", "Tab", "Shift_L", "Shift_R", "Control_L", "Control_R"):
            return
        if self._suggest_after:
            self.root.after_cancel(self._suggest_after)
            self._suggest_after = None
        text = self.new_streamer.get().strip().lstrip("@")
        min_len = 1 if any(ord(ch) > 127 for ch in text) else 2
        if len(text) < min_len or "twitch.tv" in text.lower() or "://" in text.lower():
            self._hide_suggest()
            return
        self._suggest_after = self.root.after(220, lambda q=text: self._start_suggest(q))

    def _fetch_avatar_png(self, url, size):
        if not url:
            return None
        cached = self._avatar_cache.get(url)
        if cached is not None:
            return cached or None
        try:
            raw, _ = self.manager.twitch.client.get(url)
            if not raw:
                self._avatar_cache[url] = b""
                return None
            if raw.startswith(b"\x89PNG"):
                data = raw
            else:
                result = subprocess.run(
                    [self.manager.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                     "-i", "pipe:0", "-vf", f"scale={size}:{size}", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                    input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=5)
                data = result.stdout if result.returncode == 0 and result.stdout.startswith(b"\x89PNG") else b""
            if len(self._avatar_cache) > 120:
                self._avatar_cache.clear()
            self._avatar_cache[url] = data
            return data or None
        except Exception:
            self._avatar_cache[url] = b""
            return None

    def _start_suggest(self, query):
        self._suggest_after = None
        self._suggest_seq += 1
        seq = self._suggest_seq
        avatar_size = max(32, int(40 * self.scale))

        def worker():
            try:
                found = self.manager.twitch.search_channels(query)
            except Exception:
                found = []
            # 先把文字與直播狀態送給 UI，同時抓取並轉換頭像
            enriched = []
            for entry in found:
                login, label, is_live, avatar_url = entry
                png = self._fetch_avatar_png(avatar_url, avatar_size)
                enriched.append((login, label, is_live, png))
            self._suggest_result = (seq, enriched)

        threading.Thread(target=worker, daemon=True).start()

    def _paint_suggest_selection(self):
        c = self.colors
        bg = c["field"]
        selected_bg = c.get("row", c["hover"])
        fg = c["text"]
        selected_fg = c.get("row_text", c["text"])
        hint = c["hint"]
        for idx, (row, name_lbl, login_lbl, live_lbl) in enumerate(self._suggest_rows):
            active = idx == self._suggest_index
            row_bg = selected_bg if active else bg
            row.configure(bg=row_bg)
            for child in row.winfo_children():
                if getattr(child, "_keep_bg", False):
                    continue
                if isinstance(child, tk.Frame):
                    child.configure(bg=row_bg)
                    for sub in child.winfo_children():
                        if not getattr(sub, "_keep_bg", False):
                            sub.configure(bg=row_bg)
                else:
                    child.configure(bg=row_bg)
            name_lbl.configure(bg=row_bg, fg=selected_fg if active else fg)
            if login_lbl:
                login_lbl.configure(bg=row_bg, fg=selected_fg if active else hint)
            if live_lbl and not getattr(live_lbl, "_keep_bg", False):
                live_lbl.configure(bg=row_bg, fg=hint)

    def _show_suggest(self, items):
        if not items or self.root.focus_get() is not self.streamer_entry:
            self._hide_suggest()
            return
        c = self.colors
        self._suggest_items = items
        self._suggest_rows = []
        self._suggest_photos = []
        self._suggest_index = -1
        bg = c["field"]
        border = c["border"]
        fg = c["text"]
        hint = c["hint"]
        accent = c["select"]
        live_color = "#e91916"
        avatar_size = max(32, int(38 * self.scale))

        if not self._suggest_win:
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            container = tk.Frame(win, bd=0, highlightthickness=1)
            container.pack(fill="both", expand=True)
            self._suggest_win, self._suggest_container = win, container
        container = self._suggest_container
        container.configure(bg=bg, highlightbackground=accent, highlightcolor=accent, highlightthickness=1)
        for child in container.winfo_children():
            child.destroy()

        family = self.fonts["body"].actual("family")
        base_size = self.fonts["body"].actual("size")
        title_font = (family, base_size, "bold")
        sub_font = (family, max(8, base_size - 1))

        for idx, (login, label, is_live, png) in enumerate(items):
            if idx > 0:
                divider = tk.Frame(container, bg=border, height=1)
                divider.pack(fill="x", padx=int(10 * self.scale))
            row = tk.Frame(container, bg=bg, padx=int(10 * self.scale), pady=int(7 * self.scale), cursor="hand2")
            row.pack(fill="x")

            ring_color = live_color if is_live else border
            avatar_frame = tk.Frame(row, bg=ring_color, padx=1, pady=1)
            avatar_frame._keep_bg = True
            avatar_frame.pack(side="left", padx=(0, int(10 * self.scale)))
            if png:
                photo = tk.PhotoImage(data=png)
                if photo.width() > avatar_size:
                    factor = max(1, round(photo.width() / avatar_size))
                    photo = photo.subsample(factor, factor)
                self._avatar_photos.append(photo)
                avatar_lbl = tk.Label(avatar_frame, image=photo, bg=bg, bd=0)
            else:
                initial = (label or login)[:1].upper()
                avatar_lbl = tk.Label(avatar_frame, text=initial, width=3, height=1, font=title_font,
                                      bg=c["button"], fg=fg, bd=0)
            avatar_lbl._keep_bg = True
            avatar_lbl.pack()

            if is_live:
                live_lbl = tk.Label(row, text="● 直播中", bg=bg, fg=live_color, font=sub_font,
                                    padx=int(6 * self.scale))
                live_lbl.pack(side="right")
            else:
                live_lbl = tk.Label(row, text="離線", bg=bg, fg=hint, font=sub_font,
                                    padx=int(6 * self.scale))
                live_lbl.pack(side="right")

            text_box = tk.Frame(row, bg=bg)
            text_box.pack(side="left", fill="x", expand=True)
            name_lbl = tk.Label(text_box, text=label or login, bg=bg, fg=fg, font=title_font, anchor="w")
            name_lbl.pack(fill="x", anchor="w")
            login_lbl = None
            if label.lower() != login:
                login_lbl = tk.Label(text_box, text=f"@{login}", bg=bg, fg=hint, font=sub_font, anchor="w")
                login_lbl.pack(fill="x", anchor="w")

            def bind_events(widget, i=idx):
                widget.bind("<Enter>", lambda _e, j=i: self._hover_suggest(j))
                widget.bind("<ButtonRelease-1>", lambda _e, j=i: self._pick_suggest(j))

            for w in (row, avatar_frame, avatar_lbl, live_lbl, text_box, name_lbl, login_lbl):
                if w is not None:
                    bind_events(w)
            self._suggest_rows.append((row, name_lbl, login_lbl, live_lbl))

        self._suggest_win.update_idletasks()
        w = max(self.streamer_entry.winfo_width(), int(380 * self.scale))
        h = container.winfo_reqheight() + 2
        x = self.streamer_entry.winfo_rootx() + self.streamer_entry.winfo_width() - w
        y = self.streamer_entry.winfo_rooty() + self.streamer_entry.winfo_height() + 2
        self._suggest_win.geometry(f"{w}x{h}+{max(0, x)}+{y}")
        self._suggest_win.deiconify()
        self._suggest_win.lift()

    def _hover_suggest(self, index):
        if self._suggest_index != index:
            self._suggest_index = index
            self._paint_suggest_selection()

    def _hide_suggest(self):
        if self._suggest_win:
            self._suggest_win.withdraw()
        self._suggest_items = []
        self._suggest_rows = []
        self._suggest_index = -1

    def _suggest_move(self, event):
        if not self._suggest_items:
            return None
        if self._suggest_index < 0:
            self._suggest_index = 0 if event.keysym == "Down" else len(self._suggest_items) - 1
        else:
            step = 1 if event.keysym == "Down" else -1
            self._suggest_index = max(0, min(len(self._suggest_items) - 1, self._suggest_index + step))
        self._paint_suggest_selection()
        return "break"

    def _submit_streamer(self, _event=None):
        if self._suggest_items and 0 <= self._suggest_index < len(self._suggest_items):
            self._pick_suggest(self._suggest_index)
            return "break"
        self._hide_suggest()
        self.add_streamer()
        return "break"

    def _pick_suggest(self, index=None):
        idx = self._suggest_index if index is None else index
        if 0 <= idx < len(self._suggest_items):
            login = self._suggest_items[idx][0]
            self.new_streamer.set(login)
            self._hide_suggest()
            self.add_streamer()

    def add_streamer(self):
        self._hide_suggest()
        text = self.new_streamer.get().strip().lstrip("@")
        found = identify(text) if "twitch.tv" in text.lower() else ("channel", text.lower())
        if not found or found[0] != "channel" or not re.fullmatch(r"[a-z0-9_]{2,25}", found[1]):
            messagebox.showwarning(TITLE, "請輸入頻道帳號 (英文、數字、底線) 或 twitch.tv/頻道 網址。", parent=self.root)
            return
        login = found[1]
        if any(s.login == login for s in self.settings.streamers):
            self.new_streamer.set("")
            return
        self.settings.streamers.append(J.Streamer(login))
        self.settings.save()
        self.manager.forget_live(login)
        self.new_streamer.set("")
        self.refresh_streamers()
        self.manager.poll_soon()

    def remove_streamer(self):
        for login in self.streamers.selection():
            self.settings.streamers = [s for s in self.settings.streamers if s.login != login]
            self.manager.status.pop(login, None)
            self.manager.forget_live(login)
        self.settings.save()
        self.refresh_streamers()

    def toggle_watching(self):
        self.settings.watching = self.watching.get()
        self.settings.save()
        self.manager.status.clear()
        self.refresh_streamers()
        self.manager.poll_soon()

    # ---- 任務 ----
    def _submit_urls(self, event):
        if event.state & 1:             # Shift+Enter 換行
            return None
        self.add_urls()
        return "break"

    def add_urls(self):
        rejected = []
        for text in dict.fromkeys(self.urls.get("1.0", "end").split()):
            if identify(text):
                self.manager.add(text)
            else:
                rejected.append(text)
        self.urls.delete("1.0", "end")
        if rejected:
            self.urls.insert("1.0", "\n".join(rejected))
            messagebox.showwarning(TITLE, "這些內容不是可用的網址，請修正:\n\n" + "\n".join(r[:90] for r in rejected[:8]), parent=self.root)

    def selected(self):
        chosen = self.tasks.selection()
        return next((j for j in self.manager.jobs if chosen and str(j.id) == chosen[0]), None)

    def selected_jobs(self):
        chosen = set(self.tasks.selection())
        return [j for j in self.manager.jobs if str(j.id) in chosen]

    def _box_color(self):
        return self.colors["select"]

    def _hide_box(self):
        for edge in self._box_edges:
            edge.place_forget()

    def _draw_box(self, x0, y0, x1, y1):
        left, right = min(x0, x1), max(x0, x1)
        top, bottom = min(y0, y1), max(y0, y1)
        width, height = max(1, right - left), max(1, bottom - top)
        color = self._box_color()
        for edge in self._box_edges:
            edge.configure(bg=color)
        self._box_edges[0].place(x=left, y=top, width=width, height=1)
        self._box_edges[1].place(x=left, y=bottom, width=width, height=1)
        self._box_edges[2].place(x=left, y=top, width=1, height=height)
        self._box_edges[3].place(x=right, y=top, width=1, height=height)
        for edge in self._box_edges:
            edge.lift()

    def _box_start(self, event):
        if self.tasks.identify_region(event.x, event.y) == "heading":
            self._box_state = None
            return None
        keep = bool(event.state & (0x0001 | 0x0004))       # Shift / Ctrl 保留原有選取
        base = set(self.tasks.selection()) if keep else set()
        self._box_state = (event.x, event.y, base, False)
        return None

    def _box_drag(self, event):
        if not self._box_state:
            return None
        x0, y0, base, dragging = self._box_state
        if not dragging and abs(event.x - x0) < 5 and abs(event.y - y0) < 5:
            return None
        self._box_state = (x0, y0, base, True)
        x1 = max(0, min(self.tasks.winfo_width() - 1, event.x))
        y1 = max(0, min(self.tasks.winfo_height() - 1, event.y))
        self._draw_box(x0, y0, x1, y1)
        top, bottom = min(y0, y1), max(y0, y1)
        picked = set(base)
        for item in self.tasks.get_children():
            bbox = self.tasks.bbox(item)
            if not bbox:
                continue
            iy0, ih = bbox[1], bbox[3]
            if iy0 + ih >= top and iy0 <= bottom:
                picked.add(item)
        ordered = [item for item in self.tasks.get_children() if item in picked]
        self.tasks.selection_set(ordered)
        self.update_buttons()
        return "break"

    def _box_end(self, _event):
        dragging = bool(self._box_state and self._box_state[3])
        self._box_state = None
        self._hide_box()
        return "break" if dragging else None

    def move_job(self, delta):
        jobs = self.selected_jobs()
        if not jobs:
            return
        if self.manager.move_jobs([j.id for j in jobs], delta):
            self.refresh_tasks()

    def waiting_confirm(self):
        return [j for j in list(self.manager.jobs) if j.state == J.CONFIRM]

    def stop_job(self):
        for job in self.selected_jobs():
            self.manager.request_stop(job)

    def _quit_key(self, event):
        if not isinstance(event.widget, (tk.Entry, ttk.Entry, tk.Text)):
            self.stop_job()

    def resume_job(self):
        for job in self.selected_jobs():
            if job.state in (J.PAUSED, J.ERROR) and not job.leftover:
                self.manager.resume(job)

    def keep_job(self):
        for job in self.selected_jobs():
            if job.state in (J.PAUSED, J.ERROR) and job.work and any(s.state == "done" for s in job.segments):
                self.manager.resume(job, keep_only=True)

    def discard_job(self):
        targets = [j for j in self.selected_jobs() if j.state not in J.ACTIVE and j.state != J.CONFIRM]
        if not targets:
            return
        with_work = [j for j in targets if j.work]
        if with_work:
            total = sum(j.stats.bytes for j in with_work)
            label = f"「{with_work[0].name}」" if len(targets) == 1 else f"選取的 {len(targets)} 個任務"
            if not messagebox.askyesno(
                    TITLE, f"刪除{label}已下載的 {size_text(total)} 分片？\n刪除後無法復原。", icon="warning", parent=self.root):
                return
        def run():
            for job in targets:
                self.manager.discard(job)
        threading.Thread(target=run, daemon=True).start()

    def open_job(self):
        job = self.selected()
        if job and job.output:
            self.reveal(job.output)

    @staticmethod
    def reveal(path):
        subprocess.Popen(f'explorer /select,"{path}"')

    def show_report(self):
        job = self.selected()
        if not job or not job.report:
            return
        window = tk.Toplevel(self.root)
        window.title(f"修復報告 - {job.name}")
        view = tk.Text(window, width=78, height=20, relief="flat", wrap="word", font=self.fonts["body"], padx=14, pady=14)
        theme.paint_text(view, self.colors, self.fonts)
        theme.paint_window(window, self.colors)
        for text, tag in report_text(job, self.settings.save_dir):
            view.insert("end", text, tag)
        late = [s for s in job.segments if s.downgraded and s.state == "done"]
        if late:
            view.insert("end", f"\n下載途中改用消音版　{len(late)} 片\n{ranges_text(late)}\n", "bad")
        view.configure(state="disabled")
        view.pack(fill="both", expand=True)

    def clear_done(self):
        with self.manager.lock:
            self.manager.jobs = [j for j in self.manager.jobs if j.state != J.DONE]

    def _apply_icon(self, window=None):
        path = self._icon_path
        if not path:
            return
        if window is None or window is self.root:
            try:
                self.root.iconbitmap(default=path)
                self.root.iconbitmap(path)
            except tk.TclError:
                pass
        if self._win_icons == (None, None):
            self._win_icons = _load_window_icons(path)
        _apply_win32_icon(window or self.root, *self._win_icons)

    # ---- 設定 ----
    def choose_folder(self):
        folder = filedialog.askdirectory(parent=self.root, initialdir=self.settings.save_dir, title="選擇儲存位置")
        if folder:
            self.settings.save_dir = os.path.normpath(folder)
            self.settings.save()
            self.folder_label.configure(text=self.settings.save_dir)

    def choose_temp_folder(self):
        initial = self.settings.temp_dir or self.settings.save_dir
        folder = filedialog.askdirectory(parent=self.root, initialdir=initial, title="選擇錄製暫存位置")
        if folder:
            self.settings.temp_dir = os.path.normpath(folder)
            self.settings.save()
            self.temp_label.configure(text=self.settings.temp_dir)
            self.temp_reset_btn.configure(state="normal")

    def reset_temp_folder(self):
        if self.settings.temp_dir:
            self.settings.temp_dir = ""
            self.settings.save()
            self.temp_label.configure(text="自動（優先選擇 SSD）")
            self.temp_reset_btn.configure(state="disabled")

    def update_auth_label(self):
        self.auth_label.configure(text="已設定授權" if self.settings.auth_token else "未設定授權")

    def open_auth_dialog(self):
        AuthDialog(self)

    def toggle_by_channel(self):
        self.settings.by_channel = self.by_channel.get()
        self.settings.save()

    def save_limit(self):
        try:
            value = float(self.limit.get())
        except ValueError:
            value = 0
        if not 0.1 <= value <= 10000:           # 空白、文字、0 或 nan 都還原成原本的值
            value = self.settings.limit_mb
        self.limit.set(f"{value:g}")
        mode = LIMIT_MODES[self.limit_mode.get()]
        self.limit_box.configure(state="disabled" if mode == "off" else "normal")
        if (mode, value) != (self.settings.limit_mode, self.settings.limit_mb):
            self.settings.limit_mode, self.settings.limit_mb = mode, value
            self.settings.save()

    def toggle_autostart(self):
        try:
            system.set_autostart(self.autostart.get())
            self.message.configure(
                text="已設定開機時在背景啟動（工作排程器）" if self.autostart.get() else "已取消開機時在背景啟動"
            )
        except OSError as error:
            messagebox.showerror(TITLE, f"無法變更開機啟動: {error}", parent=self.root)
            self.autostart.set(system.autostart_enabled())

    def open_feedback(self):
        """開啟官網問題回報區，並自動帶入目前軟體版本號。"""
        webbrowser.open(f"https://yuzon7.github.io/LiveKeeper/?v={__version__}#feedback")

    # ---- 視窗與系統匣 ----
    def hide(self):
        if not self.tray.visible:               # 沒有系統匣圖示就無法叫回視窗，改為正常結束
            self.quit()
            return
        self.root.withdraw()
        self.hidden = True
        self.told_hidden = True

    def show(self):
        self.hidden = False
        self.root.deiconify()
        self._apply_icon(self.root)
        self.root.lift()
        self.root.focus_force()

    def quit(self):
        active = self.manager.active()
        if active:
            if self.hidden:
                self.show()
            if not messagebox.askyesno(TITLE, f"還有 {len(active)} 個任務進行中，確定要結束？\n"
                                       "已下載的分片會保留，下次啟動時會自動續傳或可合併成影片。", icon="warning", parent=self.root):
                return
        self.quitting = True
        self.root.withdraw()
        self.manager.shutdown()
        system.keep_awake(False)
        self.tray.close()
        self.root.destroy()
        for handle in self._win_icons:
            if handle:
                _user32.DestroyIcon(handle)
        self._win_icons = (None, None)

    # ---- 定時更新 ----
    def tick(self):
        while not self.tray.events.empty() and not self.quitting:
            event = self.tray.events.get()
            if event == "open":
                self.show()
            elif event == "toggle":
                self.watching.set(not self.watching.get())
                self.toggle_watching()
            elif event == "quit":
                self.quit()
        if self.quitting:
            return
        active = self.manager.active()
        if bool(active) != self.awake:
            self.awake = bool(active)
            system.keep_awake(self.awake)       # 待機監看時不阻止睡眠，只有真的在下載時才阻止
        self.deliver_events()
        recording = sum(j.live and j.state == J.RUNNING for j in active)
        self.tray.set_tip(f"{TITLE}\n錄製中 {recording}，其他任務 {len(active) - recording}" if active else
                          f"{TITLE}\n" + ("監看中" if self.settings.watching else "已暫停監看"))
        if not self.hidden:
            if self._suggest_result is not None:
                seq, found = self._suggest_result
                self._suggest_result = None
                if seq == self._suggest_seq:
                    self._show_suggest(found)
            self.refresh_streamers()
            self.refresh_tasks()
            waiting = self.waiting_confirm()
            if waiting and not self.dialog:
                self.dialog = ConfirmDialog(self, waiting[0])
            if not self.dialog:
                need_auth = next(
                    (j for j in list(self.manager.jobs)
                     if not j.auto and j.state == J.ERROR and j.auth_needed and j.id not in self._auth_prompted),
                    None,
                )
                if need_auth:
                    self._auth_prompted.add(need_auth.id)
                    if messagebox.askyesno(
                        TITLE,
                        f"「{need_auth.name or need_auth.source}」為訂閱者限定 VOD 或目前無觀看權限。\n\n"
                        "若您已訂閱此頻道，是否立即開啟「帳號授權…」設定您的 Twitch auth-token？",
                        parent=self.root,
                    ):
                        self.open_auth_dialog()
        self.root.after(1000 if self.hidden else 400, self.tick)

    def deliver_events(self):
        """只清除事件佇列，不跳出右下角通知，也不自動開啟資料夾。"""
        if not self.manager.events:
            return
        with self.manager.lock:
            self.manager.events = []

    def refresh_tasks(self):
        jobs = list(self.manager.jobs)
        wanted = {str(j.id) for j in jobs}
        for item in self.tasks.get_children():
            if item not in wanted:
                self.tasks.delete(item)
        for index, job in enumerate(jobs):
            stats, state = job.stats, STATE_TEXT.get(job.state, "")
            running = job.state == J.RUNNING
            if running:
                state = "● 錄製中" if job.live else "下載中"
            if running and job.live:
                progress = f"已錄 {clock(stats.seconds)}"
            elif job.state in (J.ANALYZING, J.RUNNING, J.PACKAGING, J.PAUSED) and stats.total:
                progress = bar(stats.percent)
            else:
                progress = ""
            values = (job.name or job.source[:80], state, progress, size_text(stats.bytes) if stats.bytes else "",
                      f"{stats.speed / 1048576:.1f} MB/s" if running else "",
                      eta_text(stats.eta) if running and not job.live else "")
            item = str(job.id)
            if not self.tasks.exists(item):
                self.tasks.insert("", index, iid=item, values=values)
                if not self.tasks.selection():
                    self.tasks.selection_set(item)
            else:
                if tuple(map(str, self.tasks.item(item, "values"))) != values:
                    self.tasks.item(item, values=values)
                if self.tasks.index(item) != index:
                    self.tasks.move(item, "", index)
        self.update_buttons()

    def update_buttons(self):
        selected = self.selected_jobs()
        job = selected[0] if len(selected) == 1 else (selected[0] if selected else None)
        state = job.state if job else ""
        all_jobs = list(self.manager.jobs)
        chosen_ids = {j.id for j in selected}
        positions = [i for i, j in enumerate(all_jobs) if j.id in chosen_ids]
        can_stop = any(j.state in (J.WAITING, J.ANALYZING, J.RUNNING) for j in selected)
        can_resume = any(j.state in (J.PAUSED, J.ERROR) and not j.leftover for j in selected)
        can_keep = any(j.state in (J.PAUSED, J.ERROR) and j.work and any(s.state == "done" for s in j.segments) for j in selected)
        can_discard = bool(selected) and any(j.state not in J.ACTIVE and j.state != J.CONFIRM for j in selected)
        enabled = {
            "stop": can_stop,
            "resume": can_resume,
            "keep": can_keep,
            "discard": can_discard,
            "up": bool(positions) and min(positions) > 0,
            "down": bool(positions) and max(positions) < len(all_jobs) - 1,
            "open": len(selected) == 1 and bool(job and job.output),
            "report": len(selected) == 1 and bool(job and job.report),
        }
        for key, button in self.buttons.items():
            button.configure(state="normal" if enabled[key] else "disabled")
        if len(selected) > 1:
            self.buttons["discard"].configure(text=f"刪除 ({len(selected)})")
        else:
            self.buttons["discard"].configure(text="從清單移除" if state == J.DONE or not (job and job.work) else "刪除")
        text = job.message if len(selected) == 1 and job else ""
        self.message.configure(text=text or self.manager.watch_error)

    def run(self):
        self.root.mainloop()
