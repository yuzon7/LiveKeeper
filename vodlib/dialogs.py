"""對話框與格式化輔助函式 (下載確認、Twitch 帳號授權、修復報告)。"""
import os
import re
import shutil
import threading
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk

from . import __version__
from . import playlist as pl
from . import theme

TITLE = f"LiveKeeper v{__version__}"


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
        ttk.Button(guide, text="2. 從剪貼簿貼上", command=self.paste_token).pack(side="left", padx=(6, 0))

        ttk.Label(
            body,
            style="Hint.TLabel",
            text="安全步驟：① 開啟 Twitch 並確認已登入 → ② 在瀏覽器按 F12 → 切到「Application（應用程式）」→ 左側展開「Cookies」點選 https://www.twitch.tv → 找到 auth-token 並雙擊複製它的值（Value）→ ③ 回到這裡點「從剪貼簿貼上」並按「驗證並儲存」。",
            wraplength=int(520 * app.scale),
            justify="left",
        ).pack(anchor="w", pady=(2, 2))
        ttk.Label(
            body,
            style="Hint.TLabel",
            text="安全提醒：請勿將 auth-token 分享給任何人，也不要在來路不明的網頁 Console 貼上指令。本程式會以 Windows DPAPI 加密後存於 %APPDATA%\\LiveKeeper\\settings.json（僅目前 Windows 使用者可解密），只會傳送至 Twitch 官方 API。",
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
        self.status.configure(text="已開啟 Twitch，登入後請按 F12 → Application → Cookies → auth-token 複製值。")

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
        self.app._auth_expired = False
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
                    self.app._auth_expired = False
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
