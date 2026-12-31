//! 連線池化非同步 HTTP 用戶端、探測與串流下載（支援即時取消）。

use futures_util::StreamExt;
use reqwest::header::{HeaderMap, HeaderName, HeaderValue, ACCEPT_ENCODING, CONTENT_LENGTH, CONTENT_RANGE, RANGE, USER_AGENT};
use std::time::Duration;
use thiserror::Error;
use tokio_util::sync::CancellationToken;

pub const UA: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

/// 明確表示片段不存在或已被禁止存取的 HTTP 狀態碼。
pub fn is_gone(status: u16) -> bool {
    matches!(status, 403 | 404 | 410)
}

/// 伺服器可能不支援 Range 的狀態碼，探測時改用一般 GET 再試。
fn is_range_rejected(status: u16) -> bool {
    matches!(status, 400 | 405 | 416 | 501)
}

fn gone_hint(status: u16) -> &'static str {
    if is_gone(status) {
        "，網址可能已過期、影片已刪除或需要權限"
    } else {
        ""
    }
}

/// 錯誤文字會顯示在介面與通知，網址內含播放授權，必須先移除。
fn network_error(error: reqwest::Error) -> NetError {
    NetError::Network(error.without_url().to_string())
}

#[derive(Debug, Error)]
pub enum NetError {
    #[error("HTTP 錯誤 {status}{}", gone_hint(*status))]
    HttpStatus { status: u16, url: String },
    #[error("網路錯誤: {0}")]
    Network(String),
    #[error("已取消")]
    Aborted,
}

impl NetError {
    pub fn status(&self) -> Option<u16> {
        match self {
            NetError::HttpStatus { status, .. } => Some(*status),
            _ => None,
        }
    }
}

#[derive(Clone)]
pub struct HttpClient {
    client: reqwest::Client,
    raw_client: reqwest::Client,
}

impl HttpClient {
    /// `timeout_secs` 是「多久沒有收到任何資料」的上限，不是整個下載的總時間；
    /// 限速或大片段可能要下載很久，不能因此被中斷。
    pub fn new(timeout_secs: u64) -> Self {
        let client = reqwest::Client::builder()
            .user_agent(UA)
            .connect_timeout(Duration::from_secs(timeout_secs.min(15)))
            .read_timeout(Duration::from_secs(timeout_secs))
            .pool_max_idle_per_host(32)
            .gzip(true)
            .deflate(true)
            .build()
            .expect("failed to build reqwest client");

        // 不自動加 Accept-Encoding 的 client，用於雙標頭 M3U8 抓取
        let raw_client = reqwest::Client::builder()
            .user_agent(UA)
            .connect_timeout(Duration::from_secs(timeout_secs.min(15)))
            .read_timeout(Duration::from_secs(timeout_secs))
            .pool_max_idle_per_host(16)
            .no_gzip()
            .no_deflate()
            .build()
            .expect("failed to build raw reqwest client");

        Self { client, raw_client }
    }

    pub fn default_client() -> Self {
        Self::new(30)
    }

    /// 發送 GET 請求，回傳 (回應位元組, 最終網址)。
    pub async fn get(
        &self,
        url: &str,
        extra_headers: &[(&str, &str)],
        accept_encoding: Option<&str>,
    ) -> Result<(Vec<u8>, String), NetError> {
        let use_raw = accept_encoding == Some("");
        let http = if use_raw { &self.raw_client } else { &self.client };
        let mut req = http.get(url);

        let mut headers = HeaderMap::new();
        for (k, v) in extra_headers {
            if let (Ok(name), Ok(val)) = (HeaderName::from_bytes(k.as_bytes()), HeaderValue::from_str(v)) {
                headers.insert(name, val);
            }
        }
        if let Some(enc) = accept_encoding {
            if enc.is_empty() {
                headers.insert(ACCEPT_ENCODING, HeaderValue::from_static("identity"));
            } else if let Ok(val) = HeaderValue::from_str(enc) {
                headers.insert(ACCEPT_ENCODING, val);
            }
        }
        req = req.headers(headers);

        let resp = req.send().await.map_err(|e| network_error(e))?;
        let status = resp.status().as_u16();
        let final_url = resp.url().to_string();
        if !(200..300).contains(&status) {
            return Err(NetError::HttpStatus { status, url: final_url });
        }
        let body = resp.bytes().await.map_err(|e| network_error(e))?;
        Ok((body.to_vec(), final_url))
    }

    /// 發送 POST JSON 請求，回傳 (回應位元組, 最終網址)。
    pub async fn post_json(
        &self,
        url: &str,
        extra_headers: &[(&str, &str)],
        body: Vec<u8>,
    ) -> Result<(Vec<u8>, String), NetError> {
        let mut headers = HeaderMap::new();
        headers.insert(USER_AGENT, HeaderValue::from_static(UA));
        for (k, v) in extra_headers {
            if let (Ok(name), Ok(val)) = (HeaderName::from_bytes(k.as_bytes()), HeaderValue::from_str(v)) {
                headers.insert(name, val);
            }
        }
        let resp = self
            .client
            .post(url)
            .headers(headers)
            .body(body)
            .send()
            .await
            .map_err(|e| network_error(e))?;
        let status = resp.status().as_u16();
        let final_url = resp.url().to_string();
        if !(200..300).contains(&status) {
            return Err(NetError::HttpStatus { status, url: final_url });
        }
        let bytes = resp.bytes().await.map_err(|e| network_error(e))?;
        Ok((bytes.to_vec(), final_url))
    }

    /// 以 `Range: bytes=0-0` 探測片段是否可用，回傳 `(HTTP狀態碼, 檔案總大小)`。
    pub async fn probe(&self, url: &str, cancel: &CancellationToken) -> Result<(u16, u64), NetError> {
        let mut result = (0, 0);
        for ranged in [true, false] {
            let mut req = self.raw_client.get(url);
            if ranged {
                req = req.header(RANGE, "bytes=0-0");
            }
            let resp = tokio::select! {
                _ = cancel.cancelled() => return Err(NetError::Aborted),
                res = req.send() => res.map_err(network_error)?,
            };
            let status = resp.status().as_u16();
            let header = |name| resp.headers().get(name).and_then(|v| v.to_str().ok());
            let size = match status {
                206 => header(CONTENT_RANGE).and_then(|v| v.rsplit_once('/')).map(|(_, total)| total),
                200 => header(CONTENT_LENGTH),
                _ => None,
            }
            .and_then(|v| v.trim().parse::<u64>().ok())
            .unwrap_or(0);
            result = (status, size);
            if !is_range_rejected(status) {
                break;
            }
        }
        Ok(result)
    }

    /// 串流下載單個片段，透過 `on_chunk` 回呼寫入磁碟並檢查取消與限速。
    /// 回傳 HTTP 狀態碼 (200 表示完整下載成功，且若有 Content-Length 已驗證長度)。
    pub async fn download_stream<F, Fut>(
        &self,
        url: &str,
        cancel: &CancellationToken,
        mut on_chunk: F,
    ) -> Result<u16, NetError>
    where
        F: FnMut(&[u8]) -> Fut,
        Fut: std::future::Future<Output = Result<(), NetError>>,
    {
        let resp = tokio::select! {
            _ = cancel.cancelled() => return Err(NetError::Aborted),
            res = self.raw_client.get(url).send() => res.map_err(|e| network_error(e))?,
        };
        let status = resp.status().as_u16();
        if status != 200 {
            return Ok(status);
        }
        let expected_len = resp.content_length();
        let mut received = 0u64;
        let mut stream = resp.bytes_stream();
        loop {
            let next = tokio::select! {
                _ = cancel.cancelled() => return Err(NetError::Aborted),
                item = stream.next() => item,
            };
            match next {
                Some(Ok(chunk)) => {
                    if !chunk.is_empty() {
                        received += chunk.len() as u64;
                        on_chunk(&chunk).await?;
                    }
                }
                Some(Err(e)) => return Err(network_error(e)),
                None => break,
            }
        }
        if received == 0 {
            return Err(NetError::Network("內容不完整 (收到 0 位元組)".to_string()));
        }
        if let Some(expected) = expected_len {
            if received != expected {
                return Err(NetError::Network(format!(
                    "內容長度不符 (收到 {} / 預期 {})",
                    received, expected
                )));
            }
        }
        Ok(200)
    }
}
