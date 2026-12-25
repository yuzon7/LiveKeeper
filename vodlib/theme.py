"""外觀主題。

所有主題共用同一套 clam 版面，只有顏色不同。若混用 Windows 原生樣式，元件大小會不一樣，切換時畫面就會抖動。
"""
import ctypes
import tkinter as tk
import winreg
from tkinter import ttk

LIGHT = {"name": "light", "window": "#f3f3f3", "field": "#ffffff", "text": "#1a1a1a", "hint": "#5f5f5f", "good": "#0a7d32",
         "bad": "#c0281c", "select": "#0067c0", "select_text": "#ffffff",
         "button": "#fbfbfb", "hover": "#e6eef7", "border": "#c8c8c8", "disabled": "#a0a0a0",
         "row": "#d6e7f8", "row_text": "#1a1a1a"}
DARK = {"name": "dark", "window": "#1f1f23", "field": "#2a2a2f", "text": "#ececf0", "hint": "#a0a0aa", "good": "#5fd38d",
        "bad": "#ff8a80", "select": "#5b3fa8", "select_text": "#ffffff",
        "button": "#38383f", "hover": "#47474f", "border": "#4a4a53", "disabled": "#74747e"}
TWITCH = {"name": "twitch", "window": "#0e0e10", "field": "#18181b", "text": "#efeff1", "hint": "#adadb8", "good": "#5fd38d",
          "bad": "#ff8a80", "select": "#9146ff", "select_text": "#ffffff",
          "button": "#2a2a2e", "hover": "#3d3d44", "border": "#35353b", "disabled": "#6b6b75",
          "row": "#352a52", "title": "#bf94ff"}      # 仿 Twitch 網站: 近黑底、灰按鈕，紫色只作點綴
THEMES = {"淺色": LIGHT, "深色": DARK, "Twitch 紫": TWITCH}


def label_for(name):
    """設定值對應的選單文字；沒設定過就跟隨 Windows。"""
    name = name or ("dark" if system_prefers_dark() else "light")
    return next((label for label, colors in THEMES.items() if colors["name"] == name), "淺色")


def system_prefers_dark():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def apply(label, fonts, scale):
    """套用外觀並回傳色盤。"""
    style = ttk.Style()
    colors = THEMES[label]
    if style.theme_use() != "clam":
        style.theme_use("clam")         # 只在啟動時切換一次；重複切換會讓所有元件重新排版
    style.configure(".", font=fonts["body"])
    style.configure("Treeview", rowheight=int(27 * scale), font=fonts["body"])
    style.configure("Treeview.Heading", font=fonts["body"])
    style.configure("Head.TLabel", font=fonts["head"], foreground=colors.get("title", colors["text"]))
    style.configure("Hint.TLabel", foreground=colors["hint"])
    _configure_colors(style, colors, scale)
    return colors


def _configure_colors(style, c, scale):
    style.configure(".", background=c["window"], foreground=c["text"], fieldbackground=c["field"], insertcolor=c["text"],
                    bordercolor=c["border"], lightcolor=c["window"], darkcolor=c["window"], troughcolor=c["window"],
                    arrowcolor=c["text"], selectbackground=c["select"], selectforeground=c["select_text"], focuscolor=c["select"])
    style.map(".", foreground=[("disabled", c["disabled"])])
    style.configure("TButton", background=c["button"], lightcolor=c["button"], darkcolor=c["button"], padding=int(4 * scale))
    style.map("TButton", background=[("disabled", c["window"]), ("active", c["hover"])],
              lightcolor=[("disabled", c["window"]), ("active", c["hover"])],
              darkcolor=[("disabled", c["window"]), ("active", c["hover"])])
    _configure_checkbox(style, c, int(15 * scale))
    for name in ("TEntry", "TSpinbox", "TCombobox"):
        style.configure(name, lightcolor=c["field"], darkcolor=c["field"], background=c["button"], padding=int(3 * scale))
        style.map(name, bordercolor=[("focus", c["select"])], fieldbackground=[("readonly", c["field"])],
                  selectbackground=[("readonly", c["field"])], selectforeground=[("readonly", c["text"])])
    style.configure("Treeview", background=c["field"], fieldbackground=c["field"], lightcolor=c["field"], darkcolor=c["field"])
    style.map("Treeview", background=[("selected", c.get("row", c["select"]))], foreground=[("selected", c.get("row_text", c["select_text"]))])
    style.configure("Treeview.Heading", background=c["button"], lightcolor=c["button"], darkcolor=c["button"], relief="flat")
    style.map("Treeview.Heading", background=[("active", c["hover"])])
    style.configure("Vertical.TScrollbar", background=c["button"], lightcolor=c["button"], darkcolor=c["button"])
    style.map("Vertical.TScrollbar", background=[("disabled", c["window"]), ("active", c["hover"])],
              arrowcolor=[("disabled", c["disabled"])])


def _configure_checkbox(style, c, size):
    """clam 的勾選框打勾時顯示成叉，容易誤會，所以自己畫。"""
    element = c["name"] + ".indicator"
    if element not in style.element_names():
        off = _checkbox_image(size, c["field"], c["hint"], None, c["window"])
        on = _checkbox_image(size, c["select"], c["select"], c["select_text"], c["window"])
        _images.extend((off, on))      # Tk 不會保留圖片參照
        style.element_create(element, "image", off, ("selected", on))
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        (element, {"side": "left", "sticky": ""}),
        ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [("Checkbutton.label", {"sticky": "nswe"})]})]})])
    style.configure("TCheckbutton", padding=2)
    style.map("TCheckbutton", background=[("active", c["window"])])


_images = []


def _checkbox_image(size, fill, border, mark, outside):
    """畫一個方框，mark 有值時加上平滑的勾。右側多留空白與文字隔開。"""
    def rgb(color):
        return [int(color[i:i + 2], 16) for i in (1, 3, 5)]

    def distance(x, y, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        t = max(0, min(1, ((x - a[0]) * dx + (y - a[1]) * dy) / (dx * dx + dy * dy)))
        return ((x - a[0] - t * dx) ** 2 + (y - a[1] - t * dy) ** 2) ** 0.5

    points = [(size * x, size * y) for x, y in ((0.22, 0.52), (0.42, 0.72), (0.78, 0.30))]
    gap = size // 3
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            color = rgb(border if x in (0, size - 1) or y in (0, size - 1) else fill)
            if mark:
                near = min(distance(x + 0.5, y + 0.5, points[0], points[1]), distance(x + 0.5, y + 0.5, points[1], points[2]))
                cover = max(0.0, min(1.0, size * 0.065 + 0.5 - near))
                color = [round(a + (b - a) * cover) for a, b in zip(color, rgb(mark))]
            row.append("#%02x%02x%02x" % tuple(color))
        rows.append("{" + " ".join(row + [outside] * gap) + "}")
    image = tk.PhotoImage(width=size + gap, height=size)
    image.put(" ".join(rows))
    return image


def paint_window(window, colors):
    """設定視窗底色與標題列深淺。"""
    window.configure(background=colors["window"])
    if not window.winfo_ismapped():
        window.update_idletasks()       # 視窗剛建立時才需要；切換主題途中重繪會看到畫到一半的樣子
    user = ctypes.windll.user32
    user.GetParent.restype = ctypes.c_void_p
    handle = user.GetParent(ctypes.c_void_p(window.winfo_id()))
    red, green, blue = (int(colors["window"][i:i + 2], 16) for i in (1, 3, 5))
    caption = blue << 16 | green << 8 | red if colors is TWITCH else 0xFFFFFFFF     # 0xFFFFFFFF = 系統預設
    for attribute, value in ((20, int(colors is not LIGHT)), (35, caption)):        # 深色標題列、標題列顏色
        data = ctypes.c_uint(value)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(handle), attribute, ctypes.byref(data), 4)


def paint_combobox(box, colors):
    """下拉清單不是 ttk 元件，要另外上色。"""
    popup = box.tk.call("ttk::combobox::PopdownWindow", box)
    box.tk.call(f"{popup}.f.l", "configure", "-background", colors["field"], "-foreground", colors["text"],
                "-selectbackground", colors["select"], "-selectforeground", colors["select_text"])


def paint_text(widget, colors, fonts):
    widget.configure(background=colors["field"], foreground=colors["text"], insertbackground=colors["text"],
                     selectbackground=colors["select"], selectforeground=colors["select_text"],
                     highlightbackground=colors["border"], highlightcolor=colors["select"])
    for tag in ("good", "bad", "hint"):
        widget.tag_configure(tag, foreground=colors[tag])
    widget.tag_configure("head", font=fonts["head"])
