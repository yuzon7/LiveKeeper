//! Twitch 網址辨識、標題查詢與播放清單取得 (使用網頁播放器公開 GQL API)。

use crate::net::{HttpClient, NetError};
use chrono::{DateTime, Duration, Local, TimeZone, Utc};
use once_cell::sync::Lazy;
use rand::Rng;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::sync::Arc;
use thiserror::Error;
use url::Url;

pub const GQL_URL: &str = "https://gql.twitch.tv/gql";
pub const USHER_URL: &str = "https://usher.ttvnw.net";
pub const CLIENT_ID: &str = "kimne78kx3ncx6brgo4mv6wki5h1ko";
const VIDEO_FIELDS: &str = "id title status createdAt seekPreviewsURL owner{login displayName}";

static RESERVED: Lazy<HashSet<&'static str>> = Lazy::new(|| {
    ["directory", "downloads", "settings", "search", "subscriptions", "inventory", "p", "jobs", "turbo"]
        .into_iter()
        .collect()
});

static TWITCH_URL_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"(?i)^(?:https?://)?(?:www\.|m\.)?twitch\.tv/(.+)$").unwrap());
static VIDEO_PATH_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"(?:^videos|/v|/video)/(\d+)$").unwrap());
static LOGIN_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"^\w{2,25}$").unwrap());
static CDN_DESCRIBE_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"/([0-9a-f]+_(\w+)_(\d+)_(\d{9,11}))/").unwrap());

#[derive(Debug, Error)]
pub enum TwitchError {
    #[error("{0}")]
    Message(String),
    #[error("{0}")]
    RestrictedVod(String),
    #[error(transparent)]
    Net(#[from] NetError),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SourceKind {
    M3u8(String),
    Video(String),
    Channel(String),
}

#[derive(Debug, Clone, Default)]
pub struct VideoInfo {
    pub title: String,
    pub channel: String,
    pub login: String,
    pub created: Option<DateTime<Utc>>,
    pub recording: bool,
    pub sub_only_vod: bool,
    pub vod_id: String,
    pub is_live_hls: bool,
}

impl VideoInfo {
    /// 例: `2026-12-25 xQc - 直播標題`
    pub fn file_name(&self) -> String {
        let date = self
            .created
            .map(|dt| dt.with_timezone(&Local).format("%Y-%m-%d").to_string())
            .unwrap_or_default();
        let head = [date.as_str(), self.channel.as_str()]
            .into_iter()
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join(" ");
        [head.as_str(), self.title.as_str()]
            .into_iter()
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join(" - ")
    }
}

#[derive(Debug, Clone)]
pub struct ArchivedVideo {
    pub id: String,
    pub recording: bool,
    pub ended: DateTime<Utc>,
}

#[derive(Debug, Clone)]
pub struct ChannelInfo {
    pub login: String,
    pub name: String,
    pub online: bool,
    pub videos: Vec<ArchivedVideo>,
    pub stream_id: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchChannelResult {
    pub login: String,
    pub label: String,
    pub is_live: bool,
    pub avatar_url: String,
}

/// 判斷輸入種類: M3u8 / Video / Channel，無法辨識回傳 None。
pub fn identify(text: &str) -> Option<SourceKind> {
    let trimmed = text.trim().trim_matches(|c| c == '"' || c == '\'');
    if let Some(caps) = TWITCH_URL_RE.captures(trimmed) {
        let path = caps[1].split('?').next().unwrap_or("").trim_matches('/');
        if let Some(v) = VIDEO_PATH_RE.captures(path) {
            return Some(SourceKind::Video(v[1].to_string()));
        }
        let login = path.split('/').next().unwrap_or("").to_lowercase();
        if LOGIN_RE.is_match(&login) && !RESERVED.contains(login.as_str()) {
            return Some(SourceKind::Channel(login));
        }
        return None;
    }
    if let Ok(parsed) = Url::parse(trimmed) {
        if matches!(parsed.scheme(), "http" | "https") && parsed.host_str().is_some() {
            return Some(SourceKind::M3u8(trimmed.to_string()));
        }
    }
    None
}

/// 從頻道帳號、`@帳號` 或 `twitch.tv/頻道` 網址取得小寫帳號；格式不符回傳 None。
pub fn parse_login(text: &str) -> Option<String> {
    let trimmed = text.trim().trim_start_matches('@');
    let login = if trimmed.to_lowercase().contains("twitch.tv") {
        match identify(trimmed)? {
            SourceKind::Channel(login) => login,
            _ => return None,
        }
    } else {
        trimmed.to_lowercase()
    };
    let valid = (2..=25).contains(&login.len())
        && login.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_');
    valid.then_some(login)
}

fn is_vod_restricted(token_value: &str) -> bool {
    let Ok(Value::Object(map)) = serde_json::from_str::<Value>(token_value) else {
        return false;
    };
    if map
        .get("authorization")
        .and_then(|v| v.get("forbidden"))
        .and_then(|v| v.as_bool())
        .unwrap_or(false)
    {
        return true;
    }
    map.get("chansub")
        .and_then(|v| v.get("restricted_bitrates"))
        .and_then(|v| v.as_array())
        .map(|arr| arr.iter().any(|x| x.as_str() == Some("chunked")))
        .unwrap_or(false)
}

pub type TokenProvider = Arc<dyn Fn() -> String + Send + Sync>;

#[derive(Clone)]
pub struct TwitchClient {
    pub client: HttpClient,
    pub gql_url: String,
    pub usher: String,
    token_provider: TokenProvider,
}

impl TwitchClient {
    pub fn new(client: HttpClient, token_provider: TokenProvider) -> Self {
        Self {
            client,
            gql_url: GQL_URL.to_string(),
            usher: USHER_URL.to_string(),
            token_provider,
        }
    }

    pub fn with_endpoints(
        client: HttpClient,
        gql_url: String,
        usher: String,
        token_provider: TokenProvider,
    ) -> Self {
        Self {
            client,
            gql_url,
            usher,
            token_provider,
        }
    }

    fn clean_token(&self, override_token: Option<&str>) -> String {
        let raw = match override_token {
            Some(t) => t.to_string(),
            None => (self.token_provider)(),
        };
        let t = raw.trim();
        match t.get(..6) {
            Some(prefix) if prefix.eq_ignore_ascii_case("oauth ") => t[6..].trim().to_string(),
            _ => t.to_string(),
        }
    }

    async fn query(&self, query: &str, variables: Value, token_override: Option<&str>) -> Result<Value, TwitchError> {
        let token = self.clean_token(token_override);
        let auth_header;
        let mut headers: Vec<(&str, &str)> = vec![
            ("Client-ID", CLIENT_ID),
            ("Content-Type", "application/json"),
        ];
        if !token.is_empty() {
            auth_header = format!("OAuth {}", token);
            headers.push(("Authorization", &auth_header));
        }
        let body = serde_json::to_vec(&json!({ "query": query, "variables": variables }))
            .map_err(|e| TwitchError::Message(e.to_string()))?;

        let (raw, _) = match self.client.post_json(&self.gql_url, &headers, body).await {
            Ok(res) => res,
            Err(NetError::HttpStatus { status: 401, .. }) if !token.is_empty() => {
                return Err(TwitchError::Message(
                    "Twitch auth-token 無效或已過期，請到「帳號授權…」更新或清除".to_string(),
                ));
            }
            Err(e) => return Err(TwitchError::Net(e)),
        };

        let parsed: Value = serde_json::from_slice(&raw)
            .map_err(|e| TwitchError::Message(format!("Twitch 回應解析失敗: {}", e)))?;
        match parsed.get("data") {
            Some(data) if !data.is_null() => Ok(data.clone()),
            _ => Err(TwitchError::Message("Twitch 沒有回傳資料".to_string())),
        }
    }

    /// 驗證 auth-token 是否有效。成功回傳 `Some((login, display_name))`，無效回傳 `None`；
    /// 連線失敗回傳 `Err`，不能當成授權無效。
    pub async fn whoami(&self, token_override: Option<&str>) -> Result<Option<(String, String)>, NetError> {
        if self.clean_token(token_override).is_empty() {
            return Ok(None);
        }
        let data = match self
            .query("query{currentUser{login displayName}}", json!({}), token_override)
            .await
        {
            Ok(data) => data,
            Err(TwitchError::Net(e)) => return Err(e),
            Err(_) => return Ok(None),
        };
        Ok(Self::parse_current_user(&data))
    }

    fn parse_current_user(data: &Value) -> Option<(String, String)> {
        let user = data.get("currentUser")?;
        let login = user.get("login")?.as_str()?.to_string();
        if login.is_empty() {
            return None;
        }
        let display = user
            .get("displayName")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(&login)
            .to_string();
        Some((login, display))
    }

    fn parse_video_info(node: &Value) -> VideoInfo {
        let owner = node.get("owner");
        let login = owner
            .and_then(|o| o.get("login"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let display = owner
            .and_then(|o| o.get("displayName"))
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(&login)
            .to_string();
        let created = node
            .get("createdAt")
            .and_then(|v| v.as_str())
            .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
            .map(|dt| dt.with_timezone(&Utc));
        VideoInfo {
            title: node
                .get("title")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_string(),
            channel: display,
            login,
            created,
            recording: node.get("status").and_then(|v| v.as_str()) == Some("RECORDING"),
            sub_only_vod: false,
            vod_id: node
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            is_live_hls: false,
        }
    }

    pub async fn video(&self, video_id: &str) -> Result<(String, VideoInfo), TwitchError> {
        let q = format!(
            "query($id:ID!){{video(id:$id){{{}}}videoPlaybackAccessToken(id:$id,params:{{platform:\"web\",playerBackend:\"mediaplayer\",playerType:\"site\"}}){{value signature}}}}",
            VIDEO_FIELDS
        );
        let data = self.query(&q, json!({ "id": video_id }), None).await?;
        let video = data
            .get("video")
            .filter(|v| !v.is_null())
            .ok_or_else(|| TwitchError::Message("找不到這支影片，可能已刪除或過期".to_string()))?;
        let token = data
            .get("videoPlaybackAccessToken")
            .filter(|v| !v.is_null())
            .ok_or_else(|| TwitchError::Message("Twitch 拒絕提供這支影片的播放授權".to_string()))?;

        let mut info = Self::parse_video_info(video);
        if info.vod_id.is_empty() {
            info.vod_id = video_id.to_string();
        }
        info.is_live_hls = false;

        let tok_val = token.get("value").and_then(|v| v.as_str()).unwrap_or("");
        let tok_sig = token.get("signature").and_then(|v| v.as_str()).unwrap_or("");
        if is_vod_restricted(tok_val) {
            let label = if info.login.is_empty() { video_id } else { &info.login };
            return Err(TwitchError::RestrictedVod(format!(
                "此 VOD 為訂閱者限定或無觀看權限 ({})，可點下方「帳號授權…」設定訂閱帳號",
                label
            )));
        }

        let p: u32 = rand::rng().random_range(1..=9_999_999);
        let mut url = Url::parse(&format!("{}/vod/{}.m3u8", self.usher, video_id))
            .map_err(|e| TwitchError::Message(e.to_string()))?;
        url.query_pairs_mut()
            .append_pair("sig", tok_sig)
            .append_pair("token", tok_val)
            .append_pair("allow_source", "true")
            .append_pair("supported_codecs", "av1,h265,h264")
            .append_pair("p", &p.to_string());
        Ok((url.to_string(), info))
    }

    pub async fn stream(&self, login: &str) -> Result<(String, VideoInfo), TwitchError> {
        let q = "query($l:String!){user(login:$l){login displayName stream{id title createdAt}}streamPlaybackAccessToken(channelName:$l,params:{platform:\"web\",playerBackend:\"mediaplayer\",playerType:\"site\"}){value signature}}";
        let data = self.query(q, json!({ "l": login }), None).await?;
        let user = data
            .get("user")
            .filter(|v| !v.is_null())
            .ok_or_else(|| TwitchError::Message(format!("找不到頻道 {}", login)))?;
        let stream = user
            .get("stream")
            .filter(|v| !v.is_null())
            .ok_or_else(|| TwitchError::Message(format!("{} 目前沒有開台", login)))?;
        let token = data
            .get("streamPlaybackAccessToken")
            .filter(|v| !v.is_null())
            .ok_or_else(|| TwitchError::Message("Twitch 拒絕提供這個直播的播放授權".to_string()))?;

        let tok_val = token.get("value").and_then(|v| v.as_str()).unwrap_or("");
        let tok_sig = token.get("signature").and_then(|v| v.as_str()).unwrap_or("");
        let p: u32 = rand::rng().random_range(1..=9_999_999);
        let mut url = Url::parse(&format!("{}/api/channel/hls/{}.m3u8", self.usher, login))
            .map_err(|e| TwitchError::Message(e.to_string()))?;
        url.query_pairs_mut()
            .append_pair("sig", tok_sig)
            .append_pair("token", tok_val)
            .append_pair("allow_source", "true")
            .append_pair("fast_bread", "true")
            .append_pair("p", &p.to_string());

        let created = stream
            .get("createdAt")
            .and_then(|v| v.as_str())
            .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
            .map(|dt| dt.with_timezone(&Utc));
        let user_login = user
            .get("login")
            .and_then(|v| v.as_str())
            .unwrap_or(login)
            .to_string();
        let display = user
            .get("displayName")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(&user_login)
            .to_string();

        let info = VideoInfo {
            title: stream
                .get("title")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_string(),
            channel: display,
            login: user_login,
            created,
            recording: true,
            sub_only_vod: false,
            vod_id: String::new(),
            is_live_hls: true,
        };
        Ok((url.to_string(), info))
    }

    /// 優先回傳正在錄製的 VOD；若無 VOD 或 VOD 為訂閱者限定則退回即時串流 HLS。
    pub async fn live(&self, login: &str) -> Result<(String, VideoInfo), TwitchError> {
        let q = "query($l:String!){user(login:$l){stream{id} videos(first:1,type:ARCHIVE,sort:TIME){edges{node{id status}}}}}";
        let data = self.query(q, json!({ "l": login }), None).await?;
        let user = data
            .get("user")
            .filter(|v| !v.is_null())
            .ok_or_else(|| TwitchError::Message(format!("找不到頻道 {}", login)))?;
        if user.get("stream").filter(|v| !v.is_null()).is_none() {
            return Err(TwitchError::Message(format!("{} 目前沒有開台", login)));
        }
        let mut sub_only = false;
        if let Some(node) = user
            .get("videos")
            .and_then(|v| v.get("edges"))
            .and_then(|v| v.as_array())
            .and_then(|a| a.first())
            .and_then(|e| e.get("node"))
        {
            if node.get("status").and_then(|v| v.as_str()) == Some("RECORDING") {
                if let Some(vid) = node.get("id").and_then(|v| v.as_str()) {
                    match self.video(vid).await {
                        Ok(res) => return Ok(res),
                        Err(TwitchError::RestrictedVod(_)) => sub_only = true,
                        Err(TwitchError::Message(_)) => {}
                        Err(TwitchError::Net(e)) => return Err(TwitchError::Net(e)),
                    }
                }
            }
        }
        let (url, mut info) = self.stream(login).await?;
        info.sub_only_vod = sub_only;
        Ok((url, info))
    }

    /// 每 100 個一批查詢多頻道開台狀態與近期 VOD。
    pub async fn channels(&self, logins: &[String]) -> Result<Vec<ChannelInfo>, TwitchError> {
        let q = "query($l:[String!]!){users(logins:$l){login displayName stream{id} videos(first:5,type:ARCHIVE,sort:TIME){edges{node{id status createdAt lengthSeconds}}}}}";
        let mut found = Vec::new();
        for chunk in logins.chunks(100) {
            let data = self.query(q, json!({ "l": chunk }), None).await?;
            let Some(users) = data.get("users").and_then(|v| v.as_array()) else {
                continue;
            };
            for user in users.iter().filter(|u| !u.is_null()) {
                let Some(login) = user.get("login").and_then(|v| v.as_str()) else {
                    continue;
                };
                let name = user
                    .get("displayName")
                    .and_then(|v| v.as_str())
                    .unwrap_or(login)
                    .to_string();
                let stream = user.get("stream").filter(|v| !v.is_null());
                let stream_id = stream
                    .and_then(|s| s.get("id"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let mut videos = Vec::new();
                if let Some(edges) = user
                    .get("videos")
                    .and_then(|v| v.get("edges"))
                    .and_then(|v| v.as_array())
                {
                    for edge in edges {
                        let Some(node) = edge.get("node") else { continue };
                        let Some(id) = node.get("id").and_then(|v| v.as_str()) else { continue };
                        let recording = node.get("status").and_then(|v| v.as_str()) == Some("RECORDING");
                        let created = node
                            .get("createdAt")
                            .and_then(|v| v.as_str())
                            .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
                            .map(|dt| dt.with_timezone(&Utc))
                            .unwrap_or_else(Utc::now);
                        let len_secs = node.get("lengthSeconds").and_then(|v| v.as_i64()).unwrap_or(0);
                        videos.push(ArchivedVideo {
                            id: id.to_string(),
                            recording,
                            ended: created + Duration::seconds(len_secs),
                        });
                    }
                }
                found.push(ChannelInfo {
                    login: login.to_string(),
                    name,
                    online: stream.is_some(),
                    videos,
                    stream_id,
                });
            }
        }
        Ok(found)
    }

    /// 依關鍵字即時搜尋 Twitch 頻道 (支援中/日/韓/英等全語系)。
    pub async fn search_channels(&self, query: &str, limit: usize) -> Result<Vec<SearchChannelResult>, TwitchError> {
        let text = query.trim().trim_start_matches('@');
        if text.is_empty() {
            return Ok(Vec::new());
        }
        let q = "query($q:String!,$n:Int!){searchUsers(userQuery:$q,first:$n){edges{node{login displayName profileImageURL(width:70) stream{id}}}}}";
        let data = self.query(q, json!({ "q": text, "n": limit }), None).await?;
        let mut results = Vec::new();
        let mut seen = HashSet::new();
        if let Some(edges) = data
            .get("searchUsers")
            .and_then(|v| v.get("edges"))
            .and_then(|v| v.as_array())
        {
            for edge in edges {
                let Some(node) = edge.get("node").filter(|n| !n.is_null()) else {
                    continue;
                };
                let login = node
                    .get("login")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                if login.is_empty() || !seen.insert(login.clone()) {
                    continue;
                }
                let label = node
                    .get("displayName")
                    .and_then(|v| v.as_str())
                    .map(|s| s.trim())
                    .filter(|s| !s.is_empty())
                    .unwrap_or(&login)
                    .to_string();
                let avatar_url = node
                    .get("profileImageURL")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_string();
                let is_live = node.get("stream").filter(|s| !s.is_null()).is_some();
                results.push(SearchChannelResult {
                    login,
                    label,
                    is_live,
                    avatar_url,
                });
                if results.len() >= limit {
                    break;
                }
            }
        }
        Ok(results)
    }

    /// 由 CDN 網址反查標題；失敗時退回網址裡的頻道與時間。
    pub async fn describe(&self, m3u8_url: &str) -> VideoInfo {
        let Ok(parsed) = Url::parse(m3u8_url) else {
            return VideoInfo::default();
        };
        let Some(caps) = CDN_DESCRIBE_RE.captures(parsed.path()) else {
            return VideoInfo::default();
        };
        let folder = caps[1].to_string();
        let login = caps[2].to_string();
        let epoch = caps[4].parse::<i64>().ok();
        let fallback = VideoInfo {
            channel: login.clone(),
            login: login.clone(),
            created: epoch.and_then(|ts| Utc.timestamp_opt(ts, 0).single()),
            ..Default::default()
        };
        let q = format!(
            "query($l:String!){{user(login:$l){{videos(first:100,sort:TIME){{edges{{node{{{}}}}}}}}}}}",
            VIDEO_FIELDS
        );
        if let Ok(data) = self.query(&q, json!({ "l": login }), None).await {
            if let Some(edges) = data
                .get("user")
                .and_then(|u| u.get("videos"))
                .and_then(|v| v.get("edges"))
                .and_then(|e| e.as_array())
            {
                let needle = format!("/{}/", folder);
                for edge in edges {
                    if let Some(node) = edge.get("node") {
                        if node
                            .get("seekPreviewsURL")
                            .and_then(|v| v.as_str())
                            .map(|s| s.contains(&needle))
                            .unwrap_or(false)
                        {
                            return Self::parse_video_info(node);
                        }
                    }
                }
            }
        }
        fallback
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identify_sources() {
        assert_eq!(
            identify("https://www.twitch.tv/videos/123456"),
            Some(SourceKind::Video("123456".into()))
        );
        assert_eq!(
            identify("twitch.tv/shroud"),
            Some(SourceKind::Channel("shroud".into()))
        );
        assert_eq!(identify("https://twitch.tv/directory"), None);
        assert_eq!(
            identify("https://cdn.example.com/index.m3u8"),
            Some(SourceKind::M3u8("https://cdn.example.com/index.m3u8".into()))
        );
    }

    #[test]
    fn parses_channel_login() {
        assert_eq!(parse_login("@Shroud"), Some("shroud".into()));
        assert_eq!(parse_login("https://www.twitch.tv/Shroud?x=1"), Some("shroud".into()));
        assert_eq!(parse_login("https://www.twitch.tv/videos/123"), None);
        assert_eq!(parse_login("中文名稱"), None);
        assert_eq!(parse_login("a"), None);
    }

    #[test]
    fn clean_token_accepts_non_ascii_input() {
        let client = TwitchClient::new(HttpClient::default_client(), Arc::new(String::new));
        assert_eq!(client.clean_token(Some("測試字串")), "測試字串");
        assert_eq!(client.clean_token(Some(" OAuth abc ")), "abc");
    }

    #[test]
    fn detects_restricted_vod() {
        assert!(is_vod_restricted(r#"{"authorization":{"forbidden":true}}"#));
        assert!(is_vod_restricted(r#"{"chansub":{"restricted_bitrates":["chunked"]}}"#));
        assert!(!is_vod_restricted(r#"{"chansub":{"restricted_bitrates":[]}}"#));
    }
}
