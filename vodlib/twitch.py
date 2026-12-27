"""Twitch 網址辨識、標題查詢與播放清單取得 (使用網頁播放器的公開 API，不需登入)。"""
import json
import random
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .net import HttpStatusError, NetworkError

GQL_URL = "https://gql.twitch.tv/gql"
CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"     # Twitch 網頁版公開的 Client-ID
VIDEO_FIELDS = "id title status createdAt seekPreviewsURL owner{login displayName}"
RESERVED = {"directory", "downloads", "settings", "search", "subscriptions", "inventory", "p", "jobs", "turbo"}


class TwitchError(Exception):
    """可以直接顯示給使用者的 Twitch 錯誤。"""


class RestrictedVodError(TwitchError):
    """VOD 為訂閱者限定或目前無觀看權限。"""


def _is_vod_restricted(token_value):
    """判斷播放授權是否為訂閱者限定或被禁止存取。"""
    try:
        parsed = json.loads(token_value)
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    if (parsed.get("authorization") or {}).get("forbidden"):
        return True
    restricted = (parsed.get("chansub") or {}).get("restricted_bitrates") or []
    return "chunked" in restricted


@dataclass
class VideoInfo:
    title: str = ""
    channel: str = ""
    login: str = ""
    created: datetime | None = None
    recording: bool = False
    sub_only_vod: bool = False
    vod_id: str = ""
    is_live_hls: bool = False

    @property
    def file_name(self):
        """例: 2026-12-25 xQc - 直播標題"""
        date = self.created.astimezone().strftime("%Y-%m-%d") if self.created else ""
        head = " ".join(part for part in (date, self.channel) if part)
        return " - ".join(part for part in (head, self.title) if part)


@dataclass
class ArchivedVideo:
    id: str
    recording: bool
    ended: datetime


@dataclass
class Channel:
    login: str
    name: str
    online: bool
    videos: list
    stream_id: str = ""


def identify(text):
    """判斷輸入種類: ('m3u8' | 'video' | 'channel', 值)。無法辨識回傳 None。"""
    text = text.strip().strip("\"'")
    match = re.match(r"^(?:https?://)?(?:www\.|m\.)?twitch\.tv/(.+)$", text, re.I)
    if match:
        path = match[1].split("?")[0].strip("/")
        video = re.search(r"(?:^videos|/v|/video)/(\d+)$", path)
        if video:
            return "video", video[1]
        login = path.split("/")[0].lower()
        if re.fullmatch(r"\w{2,25}", login) and login not in RESERVED:
            return "channel", login
        return None
    parts = urllib.parse.urlsplit(text)
    if parts.scheme.lower() in ("http", "https") and parts.netloc:
        return "m3u8", text
    return None


class Twitch:
    def __init__(self, client, gql_url=GQL_URL, usher="https://usher.ttvnw.net", auth_token=None):
        self.client, self.gql_url, self.usher = client, gql_url, usher
        self._auth_token = auth_token

    def _token(self, override=None):
        raw = self._auth_token() if override is None and callable(self._auth_token) else (
            override if override is not None else (self._auth_token or "")
        )
        token = str(raw).strip()
        if token.lower().startswith("oauth "):
            token = token[6:].strip()
        return token

    def _query(self, query, token_override=None, **variables):
        headers = {"Client-ID": CLIENT_ID, "Content-Type": "application/json"}
        token = self._token(token_override)
        if token:
            headers["Authorization"] = f"OAuth {token}"
        body = json.dumps({"query": query, "variables": variables}).encode()
        try:
            raw, _ = self.client.get(self.gql_url, headers, body)
        except HttpStatusError as error:
            if token and error.status == 401:
                raise TwitchError("Twitch auth-token 無效或已過期，請到「帳號授權…」更新或清除") from error
            raise
        data = json.loads(raw).get("data")
        if data is None:
            raise TwitchError("Twitch 沒有回傳資料")
        return data

    def whoami(self, token=None):
        """驗證 auth-token 是否有效。成功回傳 (login, display_name)，未授權回傳 None。"""
        if not self._token(token):
            return None
        try:
            data = self._query("query{currentUser{login displayName}}", token_override=token)
        except TwitchError:
            return None
        user = data.get("currentUser")
        if not user or not user.get("login"):
            return None
        return user["login"], (user.get("displayName") or user["login"])

    @staticmethod
    def _info(node):
        owner = node.get("owner") or {}
        created = node.get("createdAt")
        return VideoInfo(title=(node.get("title") or "").strip(),
                         channel=owner.get("displayName") or owner.get("login") or "",
                         login=owner.get("login") or "",
                         created=datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None,
                         recording=node.get("status") == "RECORDING",
                         vod_id=str(node.get("id") or ""))

    def video(self, video_id):
        """回傳 (播放清單網址, VideoInfo)。"""
        data = self._query(
            "query($id:ID!){video(id:$id){" + VIDEO_FIELDS + "}"
            'videoPlaybackAccessToken(id:$id,params:{platform:"web",playerBackend:"mediaplayer",playerType:"site"})'
            "{value signature}}", id=video_id)
        if not data.get("video"):
            raise TwitchError("找不到這支影片，可能已刪除或過期")
        token = data.get("videoPlaybackAccessToken")
        if not token:
            raise TwitchError("Twitch 拒絕提供這支影片的播放授權")
        info = self._info(data["video"])
        info.vod_id = info.vod_id or str(video_id)
        info.is_live_hls = False
        if _is_vod_restricted(token.get("value", "")):
            raise RestrictedVodError(f"此 VOD 為訂閱者限定或無觀看權限 ({info.login or video_id})，可點下方「帳號授權…」設定訂閱帳號")
        query = urllib.parse.urlencode({
            "sig": token["signature"], "token": token["value"], "allow_source": "true",
            "supported_codecs": "av1,h265,h264", "p": random.randint(1, 9999999)})
        return f"{self.usher}/vod/{video_id}.m3u8?{query}", info

    def stream(self, login):
        """回傳直播頻道的即時串流播放清單 (不需開啟 VOD；只會從現在開始錄)。"""
        data = self._query(
            "query($l:String!){user(login:$l){login displayName stream{id title createdAt}}"
            'streamPlaybackAccessToken(channelName:$l,params:{platform:"web",playerBackend:"mediaplayer",playerType:"site"})'
            "{value signature}}", l=login)
        user = data.get("user")
        if not user:
            raise TwitchError(f"找不到頻道 {login}")
        stream = user.get("stream")
        if not stream:
            raise TwitchError(f"{login} 目前沒有開台")
        token = data.get("streamPlaybackAccessToken")
        if not token:
            raise TwitchError("Twitch 拒絕提供這個直播的播放授權")
        query = urllib.parse.urlencode({
            "sig": token["signature"], "token": token["value"], "allow_source": "true",
            "fast_bread": "true", "p": random.randint(1, 9999999)})
        created = stream.get("createdAt")
        info = VideoInfo(
            title=(stream.get("title") or "").strip(),
            channel=user.get("displayName") or user.get("login") or login,
            login=user.get("login") or login,
            created=datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None,
            recording=True,
            is_live_hls=True,
        )
        return f"{self.usher}/api/channel/hls/{login}.m3u8?{query}", info

    def live(self, login):
        """優先回傳正在錄製的 VOD (從開台第一秒開始)；若無 VOD 或 VOD 為訂閱者限定則改用即時串流 M3U8。"""
        data = self._query(
            "query($l:String!){user(login:$l){stream{id} "
            "videos(first:1,type:ARCHIVE,sort:TIME){edges{node{id status}}}}}", l=login)
        user = data.get("user")
        if not user:
            raise TwitchError(f"找不到頻道 {login}")
        if not user.get("stream"):
            raise TwitchError(f"{login} 目前沒有開台")
        edges = user["videos"]["edges"]
        sub_only = False
        if edges and edges[0]["node"]["status"] == "RECORDING":
            try:
                return self.video(edges[0]["node"]["id"])
            except RestrictedVodError:
                sub_only = True
            except TwitchError:
                pass
        url, info = self.stream(login)
        info.sub_only_vod = sub_only
        return url, info

    def channels(self, logins):
        """用一個請求查詢多個頻道的開台狀態與最近的 VOD (每 100 個一批)。"""
        found = []
        for start in range(0, len(logins), 100):
            data = self._query(
                "query($l:[String!]!){users(logins:$l){login displayName stream{id} "
                "videos(first:5,type:ARCHIVE,sort:TIME){edges{node{id status createdAt lengthSeconds}}}}}",
                l=logins[start:start + 100])
            for user in filter(None, data.get("users") or []):
                stream = user.get("stream")
                videos = []
                for node in (edge["node"] for edge in user["videos"]["edges"]):
                    created = datetime.fromisoformat(node["createdAt"].replace("Z", "+00:00"))
                    videos.append(ArchivedVideo(node["id"], node["status"] == "RECORDING",
                                                created + timedelta(seconds=node["lengthSeconds"] or 0)))
                found.append(Channel(user["login"], user["displayName"], bool(stream), videos,
                                     stream_id=(stream or {}).get("id") or ""))
        return found

    def search_channels(self, query, limit=6):
        """依輸入關鍵字即時推測 Twitch 頻道 (支援中/日/韓/英等全語系)。回傳 [(login, label, is_live, avatar_url)]。"""
        text = query.strip().lstrip("@")
        if not text:
            return []
        data = self._query(
            "query($q:String!,$n:Int!){searchUsers(userQuery:$q,first:$n){edges{node{"
            "login displayName profileImageURL(width:70) stream{id}}}}}",
            q=text, n=limit)
        edges = ((data.get("searchUsers") or {}).get("edges") or [])
        results, seen = [], set()
        for edge in edges:
            node = (edge or {}).get("node") or {}
            login = (node.get("login") or "").lower()
            if not login or login in seen:
                continue
            seen.add(login)
            label = (node.get("displayName") or login).strip()
            avatar = (node.get("profileImageURL") or "").strip()
            results.append((login, label, bool(node.get("stream")), avatar))
            if len(results) >= limit:
                break
        return results

    def describe(self, m3u8_url):
        """由 CDN 網址反查標題。查不到時退回網址裡的頻道與日期；標題查詢失敗不影響下載。"""
        match = re.search(r"/([0-9a-f]+_(\w+)_(\d+)_(\d{9,11}))/", urllib.parse.urlsplit(m3u8_url).path)
        if not match:
            return VideoInfo()
        folder, login, _, epoch = match.groups()
        fallback = VideoInfo(channel=login, login=login, created=datetime.fromtimestamp(int(epoch), timezone.utc))
        try:
            user = self._query("query($l:String!){user(login:$l){videos(first:100,sort:TIME){edges{node{"
                               + VIDEO_FIELDS + "}}}}}", l=login).get("user")
            for edge in (user or {}).get("videos", {}).get("edges", []):
                if f"/{folder}/" in (edge["node"].get("seekPreviewsURL") or ""):
                    return self._info(edge["node"])
        except (NetworkError, HttpStatusError, TwitchError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return fallback
