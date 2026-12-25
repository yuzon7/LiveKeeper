"""Twitch 錄製與下載 - 程式進入點。以 --tray 啟動時直接縮到系統匣。"""
import ctypes
import os
import sys
import traceback

from vodlib import __version__

ROOT = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
TITLE = f"Twitch 錄製與下載 v{__version__}"


def alert(text):
    ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x10)


def main():
    from vodlib import files, system
    from vodlib.gui import App
    from vodlib.jobs import Manager, Settings
    from vodlib.package import LEGACY_FFMPEG, find_ffmpeg

    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    try:
        lock = files.lock_file(os.path.join(ROOT, ".running.lock"), "wb")
    except OSError:
        return alert("程式已經在執行，請點系統匣 (右下角) 的圖示開啟視窗。")
    ffmpeg = find_ffmpeg([ROOT, LEGACY_FFMPEG])
    if not ffmpeg:
        return alert(f"找不到 ffmpeg.exe。已依序找過:\n\n1. {ROOT}\n2. {LEGACY_FFMPEG}\n3. 系統 PATH\n\n"
                     "請把 ffmpeg.exe 放到第 1 個資料夾後重新啟動。")
    system.lower_own_priority()
    manager = Manager(Settings.load(os.path.join(ROOT, "settings.json")), ffmpeg)
    manager.load_leftovers()
    app = App(manager, hidden="--tray" in sys.argv)
    manager.start_watching()
    app.run()
    lock.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        with open(os.path.join(ROOT, "error.log"), "w", encoding="utf-8") as log:
            traceback.print_exc(file=log)
        alert("程式發生錯誤，詳細內容已寫入 error.log。\n\n" + traceback.format_exc()[-600:])
