"""啟動時非同步檢查 GitHub 最新版本（僅查詢版本號，絕不自動下載或執行任何檔案）。"""
import json
import re

from .net import Client

_VERSION_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)$")


def parse_version(text: str) -> tuple[int, ...] | None:
    """將版本字串（如 'v1.0.3' 或 '1.0.2'）轉成純數字 tuple；無法解析回傳 None。"""
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.match(text.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


_parse_version = parse_version


def is_newer(latest: tuple[int, ...], current: tuple[int, ...]) -> bool:
    """比較兩個版本 tuple，只在 latest 嚴格大於 current 時回傳 True。"""
    size = max(len(latest), len(current))
    a = latest + (0,) * (size - len(latest))
    b = current + (0,) * (size - len(current))
    return a > b


def check_latest_version(current_version: str, repo: str = "yuzon7/LiveKeeper", timeout: int = 6) -> tuple[str, str] | None:
    """查詢 GitHub Releases 最新版本；若有較新版回傳 (tag, html_url)，否則回傳 None。"""
    current = parse_version(current_version)
    if current is None:
        return None
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {
        "User-Agent": f"LiveKeeper/{current_version}",
        "Accept": "application/vnd.github+json",
    }
    try:
        with Client(timeout=timeout) as client:
            raw, _ = client.get(url, headers=headers)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        if data.get("draft") or data.get("prerelease"):
            return None
        tag = str(data.get("tag_name") or "").strip()
        html_url = str(data.get("html_url") or "").strip()
        latest = parse_version(tag)
        if latest is None or not html_url.startswith("https://"):
            return None
        if is_newer(latest, current):
            return (tag, html_url)
        return None
    except Exception:
        return None
