//! 結構化輪轉日誌與敏感資訊遮罩。

use chrono::Local;
use once_cell::sync::Lazy;
use parking_lot::Mutex;
use regex::Regex;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};

const MAX_BYTES: u64 = 1_048_576;
const BACKUP_COUNT: usize = 3;

static PATTERNS: Lazy<Vec<(Regex, &'static str)>> = Lazy::new(|| {
    vec![
        (Regex::new(r#"(?i)\b(OAuth\s+)([^\s"',;}\]]+)"#).unwrap(), "${1}***"),
        (Regex::new(r#"(?i)(auth-token\s*=\s*)([^\s"',;&}\]]+)"#).unwrap(), "${1}***"),
        (Regex::new(r#"(?i)("auth_token"\s*:\s*")([^"]+)(")"#).unwrap(), "${1}***${3}"),
        (Regex::new(r#"(?i)(^|[^A-Za-z0-9_-])(token=)([^&\s"'<>]+)"#).unwrap(), "${1}${2}***"),
        (Regex::new(r#"(?i)(^|[^A-Za-z0-9_-])(sig=)([^&\s"'<>]+)"#).unwrap(), "${1}${2}***"),
        (Regex::new(r#"(?i)(dpapi:)([^\s"',;&}\]]+)"#).unwrap(), "${1}***"),
    ]
});

struct LogState {
    path: Option<PathBuf>,
    file: Option<File>,
}

static LOGGER: Lazy<Mutex<LogState>> = Lazy::new(|| {
    Mutex::new(LogState {
        path: None,
        file: None,
    })
});

/// 遮罩字串中的憑證、簽章與加密權杖。
pub fn redact_secrets(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    let mut result = text.to_string();
    for (re, replacement) in PATTERNS.iter() {
        result = re.replace_all(&result, *replacement).into_owned();
    }
    result
}

/// 設定 livekeeper 輪轉檔案日誌 (1 MiB x 3)，重複呼叫具冪等性。
pub fn setup_logging(data_dir: &Path) {
    let log_dir = data_dir.join("logs");
    let _ = fs::create_dir_all(&log_dir);
    let log_path = log_dir.join("livekeeper.log");

    let mut state = LOGGER.lock();
    if state.path.as_ref() == Some(&log_path) && state.file.is_some() {
        return;
    }
    if let Ok(file) = OpenOptions::new().create(true).append(true).open(&log_path) {
        state.path = Some(log_path);
        state.file = Some(file);
    }
}

fn rotate_if_needed(state: &mut LogState) {
    let Some(path) = state.path.clone() else {
        return;
    };
    let size = fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
    if size < MAX_BYTES {
        return;
    }
    state.file = None;
    for i in (1..=BACKUP_COUNT).rev() {
        let src = if i == 1 {
            path.clone()
        } else {
            PathBuf::from(format!("{}.{}", path.display(), i - 1))
        };
        let dst = PathBuf::from(format!("{}.{}", path.display(), i));
        if src.exists() {
            let _ = fs::rename(&src, &dst);
        }
    }
    if let Ok(file) = OpenOptions::new().create(true).append(true).open(&path) {
        state.file = Some(file);
    }
}

pub fn write_log(level: &str, module: &str, msg: &str) {
    let clean = redact_secrets(msg);
    let line = format!(
        "{} [{}] {}: {}\n",
        Local::now().format("%Y-%m-%d %H:%M:%S"),
        level,
        module,
        clean
    );
    let mut state = LOGGER.lock();
    rotate_if_needed(&mut state);
    if let Some(ref mut file) = state.file {
        let _ = file.write_all(line.as_bytes());
        let _ = file.flush();
    }
}

pub fn info(module: &str, msg: &str) {
    write_log("INFO", module, msg);
}

pub fn warn(module: &str, msg: &str) {
    write_log("WARNING", module, msg);
}

pub fn error(module: &str, msg: &str) {
    write_log("ERROR", module, msg);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redacts_all_secret_kinds() {
        let raw = r#"Authorization: OAuth secret123, auth-token=abc999, "auth_token":"xyz", https://x/a?token=tok1&sig=sig2, dpapi:AQAA123"#;
        let out = redact_secrets(raw);
        assert!(!out.contains("secret123"));
        assert!(!out.contains("abc999"));
        assert!(!out.contains("xyz"));
        assert!(!out.contains("tok1"));
        assert!(!out.contains("sig2"));
        assert!(!out.contains("AQAA123"));
        assert!(out.contains("OAuth ***"));
        assert!(out.contains("dpapi:***"));
    }
}
