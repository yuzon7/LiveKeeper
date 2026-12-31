//! 啟動時非同步檢查 GitHub 最新版本（僅查詢版本號，絕不自動下載）。

use crate::net::HttpClient;
use once_cell::sync::Lazy;
use regex::Regex;
use serde::Serialize;
use serde_json::Value;

static VERSION_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"^[vV]?(\d+(?:\.\d+)*)$").unwrap());

#[derive(Debug, Clone, Serialize)]
pub struct UpdateInfo {
    pub tag: String,
    pub url: String,
}

pub fn parse_version(text: &str) -> Option<Vec<u64>> {
    let caps = VERSION_RE.captures(text.trim())?;
    caps[1]
        .split('.')
        .map(|part| part.parse::<u64>().ok())
        .collect()
}

pub fn is_newer(latest: &[u64], current: &[u64]) -> bool {
    let len = latest.len().max(current.len());
    for i in 0..len {
        let a = *latest.get(i).unwrap_or(&0);
        let b = *current.get(i).unwrap_or(&0);
        if a != b {
            return a > b;
        }
    }
    false
}

pub async fn check_latest_version(current_version: &str, repo: &str) -> Option<UpdateInfo> {
    let current = parse_version(current_version)?;
    let url = format!("https://api.github.com/repos/{}/releases/latest", repo);
    let ua = format!("LiveKeeper/{}", current_version);
    let client = HttpClient::new(6);
    let (raw, _) = client
        .get(
            &url,
            &[("User-Agent", &ua), ("Accept", "application/vnd.github+json")],
            None,
        )
        .await
        .ok()?;
    let data: Value = serde_json::from_slice(&raw).ok()?;
    if data.get("draft").and_then(|v| v.as_bool()).unwrap_or(false)
        || data.get("prerelease").and_then(|v| v.as_bool()).unwrap_or(false)
    {
        return None;
    }
    let tag = data.get("tag_name").and_then(|v| v.as_str())?.trim().to_string();
    let html_url = data.get("html_url").and_then(|v| v.as_str())?.trim().to_string();
    let latest = parse_version(&tag)?;
    if !html_url.starts_with("https://") {
        return None;
    }
    if is_newer(&latest, &current) {
        Some(UpdateInfo { tag, url: html_url })
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compares_semver_versions() {
        assert!(is_newer(&parse_version("v2.0.1").unwrap(), &parse_version("2.0.0").unwrap()));
        assert!(!is_newer(&parse_version("v2.0.0").unwrap(), &parse_version("2.0.0").unwrap()));
        assert!(parse_version("bad-ver").is_none());
    }
}
