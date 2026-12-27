"""圖形介面。只在主執行緒操作 Tk；背景任務的狀態以定時輪詢取得。"""
import ctypes
import logging
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from datetime import datetime, timezone
from tkinter import filedialog, font, messagebox, ttk

from . import __version__
from . import jobs as J
from . import system, theme, update
from .dialogs import (
    TITLE,
    AuthDialog,
    ConfirmDialog,
    bar,
    clock,
    eta_text,
    ranges_text,
    report_text,
    size_text,
)
from .net import Client, HttpStatusError, NetworkError
from .tray import Tray
from .twitch import Twitch, identify

STATE_TEXT = {J.WAITING: "排隊中", J.ANALYZING: "分析中", J.CONFIRM: "等待確認", J.PACKAGING: "封裝中",
              J.PAUSED: "已暫停", J.DONE: "完成", J.ERROR: "失敗"}
LIMIT_MODES = {"玩遊戲時自動": "game", "手動 (一直限速)": "manual", "關閉": "off"}
NOTIFY_MODES = {"僅錯誤與警告": "errors", "全部通知": "all", "關閉": "off"}
NOTIFY_COOLDOWN = 60.0
CHECK = {True: "☑", False: "☐"}


def _logger(name="livekeeper.gui"):
    try:
        from . import logs
        return logs.get_logger(name)
    except Exception:
        return logging.getLogger(name)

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


class App:
    def __init__(self, manager, hidden=False):
        self.manager, self.settings = manager, manager.settings
        self.dialog, self.awake, self.hidden, self.told_hidden = None, False, False, False
        self._auth_prompted = set()
        self._auth_expired = False
        self._auth_label_expired = False
        self._update_available = None
        self._update_shown = False
        self._notified_at = {}
        self._avatar_lock = threading.Lock()
        self.quitting = False
        self.root = tk.Tk()
        self.root.report_callback_exception = self._report_tk_exception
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
        self.root.bind("<Control-q>", self._quit_key)
        self.root.bind("<Control-Q>", self._quit_key)
        try:
            self.tray = Tray(TITLE, on_endsession=self._on_endsession)
        except TypeError:
            self.tray = Tray(TITLE)
        if hidden and self.tray.visible:
            self.hide()
        self.refresh_streamers()
        self._start_update_check()
        self._start_auth_check()
        self.tick()

    def _report_tk_exception(self, exc, val, tb):
        _logger("livekeeper.gui").error("Tkinter callback error", exc_info=(exc, val, tb))

    def _on_endsession(self):
        try:
            self.manager.shutdown()
        except Exception:
            _logger("livekeeper.gui").exception("Failed during endsession shutdown")

    def _notify_manager(self, title, text, job=None, level="info"):
        notify = getattr(self.manager, "notify", None)
        if callable(notify):
            notify(title, text, job=job, level=level)
        else:
            try:
                self.manager._notify(title, text, job, level)
            except TypeError:
                self.manager._notify(title, text, job)

    def _start_update_check(self):
        def worker():
            found = update.check_latest_version(__version__)
            if found:
                self._update_available = found
        threading.Thread(target=worker, daemon=True).start()

    def _start_auth_check(self):
        token = self.settings.auth_token
        if not token:
            return

        def worker():
            try:
                with Client(timeout=8) as client:
                    user = Twitch(client, auth_token=token).whoami()
            except (NetworkError, HttpStatusError):
                return
            except Exception:
                return
            if user is None and self.settings.auth_token == token:
                self._auth_expired = True
                self._notify_manager(
                    "Twitch 授權已過期",
                    "訂閱帳號 auth-token 已失效，請點「帳號授權…」重新設定。",
                    level="error",
                )

        threading.Thread(target=worker, daemon=True).start()

    def apply_theme(self):
        """套用外觀，包含已經開著的視窗。"""
        self.colors = theme.apply(self.theme.get(), self.fonts, self.scale)
        ttk.Style().configure("Warn.TLabel", foreground=self.colors["bad"])
        if hasattr(self, "update_label"):
            self.update_label.configure(
                bg=self.colors["window"],
                fg=self.colors.get("title", self.colors["select"]),
            )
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
        ttk.Label(footer, text="外觀").pack(side="left", padx=(0, 4))
        self.theme = tk.StringVar(value=theme.label_for(self.settings.theme))
        box = ttk.Combobox(footer, textvariable=self.theme, values=list(theme.THEMES), state="readonly", width=10)
        box.pack(side="left")
        box.bind("<<ComboboxSelected>>", lambda _: (box.selection_clear(), self.change_theme()))
        ttk.Label(footer, text="通知").pack(side="left", padx=(8, 4))
        current_notify = getattr(self.settings, "notify_mode", "errors")
        self.notify_mode = tk.StringVar(
            value=next((k for k, v in NOTIFY_MODES.items() if v == current_notify), "僅錯誤與警告")
        )
        notify_box = ttk.Combobox(footer, textvariable=self.notify_mode, values=list(NOTIFY_MODES), state="readonly", width=12)
        notify_box.pack(side="left")
        notify_box.bind("<<ComboboxSelected>>", lambda _: (notify_box.selection_clear(), self.save_notify_mode()))
        ttk.Button(footer, text="回報問題", command=self.open_feedback).pack(side="left", padx=(8, 0))
        self.update_label = tk.Label(footer, text="", cursor="hand2", font=self.fonts["body"])
        self.update_label.bind("<Button-1>", lambda _: self.open_update_url())
        self.autostart = tk.BooleanVar(value=system.autostart_enabled())
        ttk.Checkbutton(footer, text="開機時在背景啟動", variable=self.autostart, command=self.toggle_autostart).pack(side="right")
        self.limit = tk.StringVar(value=f"{self.settings.limit_mb:g}")
        self.limit_mode = tk.StringVar(value=next((k for k, v in LIMIT_MODES.items() if v == self.settings.limit_mode), "玩遊戲時自動"))
        ttk.Label(footer, text="MB/s").pack(side="right", padx=(4, 12))
        self.limit_box = ttk.Spinbox(footer, textvariable=self.limit, from_=1, to=200, increment=1, width=6, command=self.save_limit)
        self.limit_box.pack(side="right")
        self.limit_box.bind("<FocusOut>", lambda _: self.save_limit())
        self.limit_box.bind("<Return>", lambda _: self.save_limit())
        ttk.Label(footer, text="上限").pack(side="right", padx=(8, 4))
        modes = ttk.Combobox(footer, textvariable=self.limit_mode, values=list(LIMIT_MODES), state="readonly", width=14)
        modes.pack(side="right")
        modes.bind("<<ComboboxSelected>>", lambda _: (modes.selection_clear(), self.save_limit()))
        ttk.Label(footer, text="限速").pack(side="right", padx=4)
        self.limit_box.configure(state="disabled" if self.settings.limit_mode == "off" else "normal")

        self.message = ttk.Label(main, text="", style="Hint.TLabel", wraplength=int(960 * self.scale), justify="left")
        self.message.pack(side="bottom", fill="x", pady=(6, 0))
        buttons = ttk.Frame(main)
        buttons.pack(side="bottom", fill="x", pady=(8, 0))
        self.buttons = {}
        for key, text, command in (("stop", "停止 (Ctrl+Q)", self.stop_job), ("resume", "繼續", self.resume_job),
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
    def _snapshot_streamers(self):
        snap = getattr(self.settings, "snapshot_streamers", None)
        return snap() if callable(snap) else list(self.settings.streamers)

    def _update_streamers(self, mutator):
        updater = getattr(self.settings, "update_streamers", None)
        if callable(updater):
            return updater(mutator)
        return mutator(self.settings.streamers)

    def refresh_streamers(self):
        wanted = {s.login: s for s in self._snapshot_streamers()}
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
        if not login or column not in ("#3", "#4"):
            return
        toggled_record_on = False
        found = False

        def mutate(items):
            nonlocal toggled_record_on, found
            streamer = next((s for s in items if s.login == login), None)
            if not streamer:
                return
            found = True
            if column == "#3":
                streamer.record = not streamer.record
                toggled_record_on = streamer.record
            else:
                streamer.vod = not streamer.vod
                streamer.since = datetime.now(timezone.utc).isoformat() if streamer.vod else ""

        self._update_streamers(mutate)
        if not found:
            return
        if toggled_record_on:
            self.manager.forget_live(login)
        self.settings.save()
        self.refresh_streamers()
        self.manager.poll_soon()

    def move_streamer(self, delta):
        chosen = self.streamers.selection()
        if not chosen or delta not in (-1, 1):
            return
        login = chosen[0]
        moved = False

        def swap(items):
            nonlocal moved
            idx = next((i for i, s in enumerate(items) if s.login == login), -1)
            other = idx + delta
            if 0 <= idx and 0 <= other < len(items):
                items[idx], items[other] = items[other], items[idx]
                moved = True

        self._update_streamers(swap)
        if not moved:
            return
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
        self._streamer_drag = [row, event.y, False, False]  # [login, y0, dragging, moved]

    def _streamer_drag_motion(self, event):
        if not self._streamer_drag:
            return
        login, y0, dragging, _moved = self._streamer_drag
        if not dragging and abs(event.y - y0) < 6:
            return
        self._streamer_drag[2] = True
        target = self.streamers.identify_row(event.y)
        if not target or target == login:
            return
        changed = False

        def reorder(items):
            nonlocal changed
            src = next((i for i, s in enumerate(items) if s.login == login), -1)
            dst = next((i for i, s in enumerate(items) if s.login == target), -1)
            if src >= 0 and dst >= 0 and src != dst:
                item = items.pop(src)
                items.insert(dst, item)
                changed = True

        self._update_streamers(reorder)
        if changed:
            self._streamer_drag[3] = True
            self.refresh_streamers()
            self.streamers.selection_set(login)

    def _streamer_drag_end(self, _event):
        drag = self._streamer_drag
        self._streamer_drag = None
        if drag and drag[3]:
            self.settings.save()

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

    def _fetch_avatar_png(self, url, size, client=None):
        if not url:
            return None
        with self._avatar_lock:
            cached = self._avatar_cache.get(url)
        if cached is not None:
            return cached or None
        own_client = client is None
        http_client = Client(timeout=5) if own_client else client
        try:
            raw, _ = http_client.get(url)
            if not raw:
                data = b""
            elif raw.startswith(b"\x89PNG"):
                data = raw
            else:
                result = subprocess.run(
                    [self.manager.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                     "-i", "pipe:0", "-vf", f"scale={size}:{size}", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                    input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=5)
                data = result.stdout if result.returncode == 0 and result.stdout.startswith(b"\x89PNG") else b""
            with self._avatar_lock:
                if len(self._avatar_cache) > 120:
                    self._avatar_cache.clear()
                self._avatar_cache[url] = data
            return data or None
        except Exception:
            with self._avatar_lock:
                self._avatar_cache[url] = b""
            return None
        finally:
            if own_client:
                http_client.close()

    def _start_suggest(self, query):
        self._suggest_after = None
        self._suggest_seq += 1
        seq = self._suggest_seq
        avatar_size = max(32, int(40 * self.scale))

        def worker():
            try:
                with Client(timeout=6) as search_client:
                    found = Twitch(search_client).search_channels(query)
            except Exception:
                found = []
            if seq != self._suggest_seq:
                return
            # 1. 立即回傳文字、直播狀態與已快取頭像，讓下拉選單瞬間出現不卡打字
            initial = []
            missing_urls = []
            with self._avatar_lock:
                for login, label, is_live, avatar_url in found:
                    cached = self._avatar_cache.get(avatar_url) if avatar_url else None
                    png = cached or None if cached is not None else None
                    initial.append((login, label, is_live, png))
                    if avatar_url and cached is None and avatar_url not in missing_urls:
                        missing_urls.append(avatar_url)
            self._suggest_result = (seq, initial)
            if not missing_urls or seq != self._suggest_seq:
                return
            # 2. 背景併行抓取缺少的頭像，抓到後再平滑補上
            fetched = {}
            with Client(timeout=5) as avatar_client:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = {
                        pool.submit(self._fetch_avatar_png, url, avatar_size, avatar_client): url
                        for url in missing_urls
                    }
                    for fut, url in futures.items():
                        if seq != self._suggest_seq:
                            break
                        try:
                            fetched[url] = fut.result()
                        except Exception:
                            fetched[url] = None
            if seq != self._suggest_seq or not any(fetched.values()):
                return
            enriched = []
            with self._avatar_lock:
                for login, label, is_live, avatar_url in found:
                    cached = self._avatar_cache.get(avatar_url) if avatar_url else None
                    png = cached or None if cached is not None else fetched.get(avatar_url)
                    enriched.append((login, label, is_live, png))
            if seq == self._suggest_seq:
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
        same_logins = [it[0] for it in self._suggest_items] == [it[0] for it in items]
        prev_index = self._suggest_index if same_logins else -1
        self._suggest_items = items
        self._suggest_rows = []
        self._avatar_photos.clear()
        self._suggest_index = prev_index if 0 <= prev_index < len(items) else -1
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

        if self._suggest_index >= 0:
            self._paint_suggest_selection()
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
        self._avatar_photos.clear()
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
        added = False

        def append_if_missing(items):
            nonlocal added
            if not any(s.login == login for s in items):
                items.append(J.Streamer(login))
                added = True

        self._update_streamers(append_if_missing)
        if not added:
            self.new_streamer.set("")
            return
        self.settings.save()
        self.manager.forget_live(login)
        self.new_streamer.set("")
        self.refresh_streamers()
        self.manager.poll_soon()

    def remove_streamer(self):
        selected = set(self.streamers.selection())
        if not selected:
            return
        self._update_streamers(lambda items: items.__setitem__(slice(None), [s for s in items if s.login not in selected]))
        for login in selected:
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
        selected = self.selected_jobs()
        if not selected:
            return
        live_jobs = [j for j in selected if j.live and j.state == J.RUNNING]
        if live_jobs:
            label = (
                f"「{live_jobs[0].name or live_jobs[0].source}」"
                if len(live_jobs) == 1
                else f"選取的 {len(live_jobs)} 個進行中直播錄製"
            )
            if not messagebox.askyesno(
                TITLE,
                f"確定要停止{label}？\n停止後可再按「繼續」或「保留並合併」。",
                icon="warning",
                parent=self.root,
            ):
                return
        for job in selected:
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
        subprocess.Popen(["explorer.exe", f"/select,{os.path.normpath(path)}"])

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
        self._auth_label_expired = bool(self._auth_expired and self.settings.auth_token)
        if self._auth_label_expired:
            self.auth_label.configure(text="授權已過期", style="Warn.TLabel")
        elif self.settings.auth_token:
            self.auth_label.configure(text="已設定授權", style="Hint.TLabel")
        else:
            self.auth_label.configure(text="未設定授權", style="Hint.TLabel")

    def open_auth_dialog(self):
        AuthDialog(self)

    def save_notify_mode(self):
        mode = NOTIFY_MODES.get(self.notify_mode.get(), "errors")
        if getattr(self.settings, "notify_mode", "errors") != mode:
            self.settings.notify_mode = mode
            self.settings.save()

    def open_update_url(self):
        if self._update_available:
            webbrowser.open(self._update_available[1])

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
                text="已設定開機時在背景啟動" if self.autostart.get() else "已取消開機時在背景啟動"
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

    def quit(self, force=False):
        if self.quitting:
            return
        active = self.manager.active()
        if active and not force:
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
            elif event == "endsession":
                self.quit(force=True)
        if self.quitting:
            return
        active = self.manager.active()
        if bool(active) != self.awake:
            self.awake = bool(active)
            system.keep_awake(self.awake)       # 待機監看時不阻止睡眠，只有真的在下載時才阻止
        self.deliver_events()
        with self.manager.lock:
            all_jobs = list(self.manager.jobs)
        recording = sum(j.live and j.state == J.RUNNING for j in active)
        errors = sum(j.state == J.ERROR for j in all_jobs)
        if active:
            tip_status = f"錄製中 {recording}，其他任務 {len(active) - recording}"
        else:
            tip_status = "監看中" if self.settings.watching else "已暫停監看"
        if errors:
            tip_status += f"，失敗 {errors}"
        self.tray.set_tip(f"{TITLE}\n{tip_status}")
        if not self.hidden:
            if self._update_available and not self._update_shown:
                self._update_shown = True
                tag, _url = self._update_available
                display_tag = tag if tag.lower().startswith("v") else f"v{tag}"
                self.update_label.configure(text=f"有新版 {display_tag} →")
                self.update_label.pack(side="left", padx=(8, 0))
            if self._auth_expired != self._auth_label_expired:
                self.update_auth_label()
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
                    (j for j in all_jobs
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
        """依通知設定分級顯示系統匣氣泡，並以 60 秒冷卻避免重複轟炸。"""
        if not self.manager.events:
            return
        with self.manager.lock:
            pending, self.manager.events = self.manager.events, []
        mode = getattr(self.settings, "notify_mode", "errors")
        if mode == "off":
            return
        now = time.monotonic()
        if len(self._notified_at) > 200:
            self._notified_at = {k: ts for k, ts in self._notified_at.items() if now - ts < NOTIFY_COOLDOWN}
        for ev in pending:
            title, text, job, *rest = ev
            level = rest[0] if rest else "info"
            if mode == "errors" and level != "error":
                continue
            job_key = getattr(job, "id", text) if job is not None else text
            key = (title, job_key)
            last = self._notified_at.get(key)
            if last is not None and now - last < NOTIFY_COOLDOWN:
                continue
            self._notified_at[key] = now
            self.tray.notify(title, text)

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
