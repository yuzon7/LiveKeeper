//! 檔名正規化、原子 JSON 讀寫、SSD 偵測、分片完整性檢查與暫存資料夾鎖定。

use chrono::Local;
use once_cell::sync::Lazy;
use regex::Regex;
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;
use uuid::Uuid;

pub const TEMP_PREFIX: &str = ".m3u8tmp_";
pub const LOCK_NAME: &str = ".m3u8dl.lock";
pub const INFO_NAME: &str = "info.json";
pub const RESERVE_BYTES: u64 = 20 * 1024 * 1024 * 1024;

static SEGMENT_FILE_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"^seg_\d{6}\.(ts|mp4|m4s)$").unwrap());
static MP4_SUFFIX_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"(?i)\.mp4$").unwrap());
static INVALID_CHARS_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r#"[\\/:*?"<>|\x00-\x1f]"#).unwrap());
static WHITESPACE_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"\s+").unwrap());
static RESERVED_NAME_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"(?i)^(CON|PRN|AUX|NUL|COM\d|LPT\d)(\..*)?$").unwrap());
static LEGACY_FOLDER_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"^\d{4}-\d\d-\d\d (.+?)(?: - |$)").unwrap());

fn write_bytes_durable(path: &Path, payload: &[u8]) -> std::io::Result<()> {
    let tmp = PathBuf::from(format!("{}.tmp", path.display()));
    {
        let mut out = File::create(&tmp)?;
        out.write_all(payload)?;
        out.flush()?;
        out.sync_all()?;
    }
    fs::rename(&tmp, path)
}

pub fn read_json_object(path: &Path) -> Option<Map<String, Value>> {
    let raw = fs::read_to_string(path).ok()?;
    match serde_json::from_str::<Value>(&raw).ok()? {
        Value::Object(map) => Some(map),
        _ => None,
    }
}

pub fn write_json_atomic(path: &Path, value: &Value, pretty: bool, backup: bool) -> std::io::Result<()> {
    let payload = if pretty {
        serde_json::to_vec_pretty(value)
    } else {
        serde_json::to_vec(value)
    }
    .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;

    if backup && path.exists() {
        if let Ok(existing) = fs::read(path) {
            if let Ok(Value::Object(_)) = serde_json::from_slice::<Value>(&existing) {
                let bak = PathBuf::from(format!("{}.bak", path.display()));
                let _ = write_bytes_durable(&bak, &existing);
            }
        }
    }
    write_bytes_durable(path, &payload)
}

/// 取得並建立 `%APPDATA%\LiveKeeper`。
pub fn app_data_dir(app_name: &str) -> PathBuf {
    let base = std::env::var_os("APPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            std::env::var_os("USERPROFILE")
                .map(|p| PathBuf::from(p).join("AppData").join("Roaming"))
                .unwrap_or_else(|| PathBuf::from("."))
        });
    let path = base.join(app_name);
    let _ = fs::create_dir_all(&path);
    path
}

/// 首次升級至 APPDATA 時，自動把程式旁舊 settings.json (.bak) 複製過去。
pub fn migrate_legacy_settings(legacy_dir: &Path, data_dir: &Path) -> bool {
    if legacy_dir.eq_ignore_ascii_case_path(data_dir) {
        return false;
    }
    let dst = data_dir.join("settings.json");
    let src = legacy_dir.join("settings.json");
    let src_bak = legacy_dir.join("settings.json.bak");
    if dst.exists() || (!src.is_file() && !src_bak.is_file()) {
        return false;
    }
    let _ = fs::create_dir_all(data_dir);
    if src.is_file() {
        let _ = fs::copy(&src, &dst);
    }
    if src_bak.is_file() {
        let _ = fs::copy(&src_bak, data_dir.join("settings.json.bak"));
    }
    true
}

trait PathEqIgnoreCase {
    fn eq_ignore_ascii_case_path(&self, other: &Path) -> bool;
}

impl PathEqIgnoreCase for Path {
    fn eq_ignore_ascii_case_path(&self, other: &Path) -> bool {
        let a = self.canonicalize().unwrap_or_else(|_| self.to_path_buf());
        let b = other.canonicalize().unwrap_or_else(|_| other.to_path_buf());
        a.to_string_lossy().eq_ignore_ascii_case(&b.to_string_lossy())
    }
}

/// 快速檢查分片是否非空、尾端非全 0x00 損壞，且具備合法 TS / MP4 標頭。
pub fn is_valid_segment(path: &Path) -> bool {
    let Ok(meta) = fs::metadata(path) else {
        return false;
    };
    if !meta.is_file() || meta.len() == 0 {
        return false;
    }
    let size = meta.len();
    let Ok(mut file) = File::open(path) else {
        return false;
    };
    let head_len = size.min(564) as usize;
    let mut head = vec![0u8; head_len];
    if file.read_exact(&mut head).is_err() {
        return false;
    }
    let tail_start = size.saturating_sub(188);
    if file.seek(SeekFrom::Start(tail_start)).is_err() {
        return false;
    }
    let tail_len = (size - tail_start) as usize;
    let mut tail = vec![0u8; tail_len];
    if file.read_exact(&mut tail).is_err() {
        return false;
    }
    if !tail.iter().any(|&b| b != 0) {
        return false;
    }
    let ext = path
        .extension()
        .map(|e| e.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    match ext.as_str() {
        "ts" => size >= 188 && head[0] == 0x47 && (size < 376 || head[188] == 0x47),
        "mp4" | "m4s" => {
            size >= 16
                && matches!(
                    &head[4..8],
                    b"ftyp" | b"styp" | b"moof" | b"sidx" | b"mdat" | b"free" | b"prft" | b"emsg" | b"moov"
                )
        }
        _ => true,
    }
}

/// 清理 Windows 不允許的檔名字元，保留中文與常用符號。
pub fn safe_name(name: &str, fallback: Option<&str>) -> String {
    let no_ext = MP4_SUFFIX_RE.replace(name.trim(), "");
    let replaced = INVALID_CHARS_RE.replace_all(&no_ext, "_");
    let collapsed = WHITESPACE_RE.replace_all(&replaced, " ");
    let truncated: String = collapsed.chars().take(120).collect();
    let mut clean = truncated.trim().trim_end_matches(|c| c == '.' || c == ' ').to_string();
    if RESERVED_NAME_RE.is_match(&clean) {
        clean = format!("_{}", clean);
    }
    if !clean.is_empty() {
        return clean;
    }
    if let Some(fb) = fallback {
        if !fb.is_empty() {
            return fb.to_string();
        }
    }
    Local::now().format("twitch_vod_%Y%m%d_%H%M%S").to_string()
}

pub fn unique_path(directory: &Path, name: &str) -> PathBuf {
    let mut candidate = directory.join(format!("{}.mp4", name));
    let mut n = 1usize;
    while candidate.exists() {
        candidate = directory.join(format!("{}_{}.mp4", name, n));
        n += 1;
    }
    candidate
}

fn drive_letter(path: &Path) -> Option<char> {
    let s = path.to_string_lossy();
    let trimmed = s.strip_prefix(r"\\?\").unwrap_or(&s);
    let mut chars = trimmed.chars();
    let first = chars.next()?;
    let second = chars.next()?;
    if first.is_ascii_alphabetic() && second == ':' {
        Some(first.to_ascii_uppercase())
    } else {
        None
    }
}

/// 詢問 Windows 該磁碟是否無尋軌延遲 (SSD)。無法判斷時視為 HDD。
#[cfg(windows)]
pub fn is_ssd(path: &Path) -> bool {
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
    };
    use windows_sys::Win32::System::IO::DeviceIoControl;

    #[repr(C)]
    struct StoragePropertyQuery {
        property_id: i32,
        query_type: i32,
        additional: [u8; 4],
    }
    #[repr(C)]
    struct DeviceSeekPenaltyDescriptor {
        version: u32,
        size: u32,
        incurs_seek_penalty: u8,
    }

    let Some(letter) = drive_letter(path) else {
        return false;
    };
    let dev: Vec<u16> = format!("\\\\.\\{}:", letter)
        .encode_utf16()
        .chain(std::iter::once(0))
        .collect();

    unsafe {
        let handle = CreateFileW(
            dev.as_ptr(),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            std::ptr::null(),
            OPEN_EXISTING,
            0,
            std::ptr::null_mut(),
        );
        if handle == INVALID_HANDLE_VALUE || handle.is_null() {
            return false;
        }
        let query = StoragePropertyQuery {
            property_id: 7, // StorageDeviceSeekPenaltyProperty
            query_type: 0,  // PropertyStandardQuery
            additional: [0; 4],
        };
        let mut answer = DeviceSeekPenaltyDescriptor {
            version: 0,
            size: 0,
            incurs_seek_penalty: 1,
        };
        let mut returned: u32 = 0;
        let ok = DeviceIoControl(
            handle,
            0x2D1400, // IOCTL_STORAGE_QUERY_PROPERTY
            &query as *const _ as *const _,
            std::mem::size_of::<StoragePropertyQuery>() as u32,
            &mut answer as *mut _ as *mut _,
            std::mem::size_of::<DeviceSeekPenaltyDescriptor>() as u32,
            &mut returned,
            std::ptr::null_mut(),
        );
        CloseHandle(handle);
        ok != 0 && answer.incurs_seek_penalty == 0
    }
}

#[cfg(not(windows))]
pub fn is_ssd(_path: &Path) -> bool {
    false
}

/// 查詢路徑所在磁碟的可用位元組數。
#[cfg(windows)]
pub fn free_bytes(path: &Path) -> Option<u64> {
    use windows_sys::Win32::Storage::FileSystem::GetDiskFreeSpaceExW;

    let target = drive_letter(path)
        .map(|l| format!("{}:\\", l))
        .unwrap_or_else(|| path.to_string_lossy().to_string());
    let wide: Vec<u16> = target.encode_utf16().chain(std::iter::once(0)).collect();
    let mut free_avail: u64 = 0;
    let ok = unsafe {
        GetDiskFreeSpaceExW(
            wide.as_ptr(),
            &mut free_avail,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    };
    if ok != 0 {
        Some(free_avail)
    } else {
        None
    }
}

#[cfg(not(windows))]
pub fn free_bytes(_path: &Path) -> Option<u64> {
    None
}

pub fn temp_roots(save_dir: &Path) -> Vec<PathBuf> {
    let local = std::env::var_os("LOCALAPPDATA")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
        .join("Temp")
        .join("TwitchVOD");
    let mut roots = vec![local.clone()];

    #[cfg(windows)]
    {
        use windows_sys::Win32::Storage::FileSystem::GetDriveTypeW;
        let local_drive = drive_letter(&local);
        let save_drive = drive_letter(save_dir);
        for letter in 'A'..='Z' {
            if Some(letter) == local_drive || Some(letter) == save_drive {
                continue;
            }
            let wide: Vec<u16> = format!("{}:\\", letter)
                .encode_utf16()
                .chain(std::iter::once(0))
                .collect();
            let dtype = unsafe { GetDriveTypeW(wide.as_ptr()) };
            if dtype == 3 {
                // DRIVE_FIXED
                roots.push(PathBuf::from(format!("{}:\\TwitchVOD_temp", letter)));
            }
        }
    }
    roots.push(save_dir.to_path_buf());
    roots
}

pub fn choose_temp_root(save_dir: &Path, needed: u64) -> PathBuf {
    let threshold = needed.saturating_add(RESERVE_BYTES);
    if is_ssd(save_dir) {
        match free_bytes(save_dir) {
            None => return save_dir.to_path_buf(),
            Some(free) if free >= threshold => return save_dir.to_path_buf(),
            _ => {}
        }
    }
    let save_drive = drive_letter(save_dir);
    let mut best = save_dir.to_path_buf();
    let mut best_free = 0u64;
    let roots = temp_roots(save_dir);
    for root in roots.iter().take(roots.len().saturating_sub(1)) {
        if drive_letter(root) == save_drive {
            continue;
        }
        let Some(free) = free_bytes(root) else {
            continue;
        };
        if free >= threshold && free > best_free && is_ssd(root) {
            best = root.clone();
            best_free = free;
        }
    }
    best
}

/// 取得排他性檔案鎖 (非阻塞)。關閉 File handle 即自動釋放。
#[cfg(windows)]
pub fn lock_file_exclusive(path: &Path) -> std::io::Result<File> {
    use std::os::windows::fs::OpenOptionsExt;
    // share_mode(0) 表示完全排他鎖：其他行程無法開啟同一檔案，且行程崩潰時 Windows 會自動釋放
    OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .share_mode(0)
        .open(path)
}

#[cfg(not(windows))]
pub fn lock_file_exclusive(path: &Path) -> std::io::Result<File> {
    OpenOptions::new().read(true).write(true).create(true).open(path)
}

/// 暫存工作資料夾 (持鎖以區分執行中與上次殘留)。
pub struct WorkFolder {
    pub path: PathBuf,
    lock: Option<File>,
}

impl WorkFolder {
    pub fn create(
        root: &Path,
        name: &str,
        folder_name: &str,
        extra: Map<String, Value>,
    ) -> std::io::Result<Self> {
        let short_id = &Uuid::new_v4().simple().to_string()[..6];
        let folder = root.join(format!(
            "{}{}_{}",
            TEMP_PREFIX,
            Local::now().format("%Y%m%d_%H%M%S"),
            short_id
        ));
        fs::create_dir_all(&folder)?;
        let lock = lock_file_exclusive(&folder.join(LOCK_NAME))?;
        let work = Self {
            path: folder,
            lock: Some(lock),
        };
        let mut fields = extra;
        fields.insert("name".to_string(), Value::String(name.to_string()));
        fields.insert("folder".to_string(), Value::String(folder_name.to_string()));
        work.update_info(fields);
        Ok(work)
    }

    pub fn read_info(&self) -> Map<String, Value> {
        let base = self.path.join(INFO_NAME);
        let bak = PathBuf::from(format!("{}.bak", base.display()));
        let tmp = PathBuf::from(format!("{}.tmp", base.display()));
        for candidate in [base, bak, tmp] {
            if let Some(map) = read_json_object(&candidate) {
                return map;
            }
        }
        Map::new()
    }

    pub fn update_info(&self, fields: Map<String, Value>) {
        let mut info = self.read_info();
        for (k, v) in fields {
            info.insert(k, v);
        }
        let _ = write_json_atomic(&self.path.join(INFO_NAME), &Value::Object(info), false, true);
    }

    pub fn name(&self) -> String {
        let info = self.read_info();
        let raw = info.get("name").and_then(|v| v.as_str()).unwrap_or("");
        if !raw.is_empty() {
            safe_name(raw, None)
        } else {
            let base = self
                .path
                .file_name()
                .map(|s| s.to_string_lossy().to_string())
                .unwrap_or_default();
            format!("recovered_{}", base.strip_prefix(TEMP_PREFIX).unwrap_or(&base))
        }
    }

    pub fn folder_name(&self) -> String {
        let info = self.read_info();
        let mut name = info
            .get("folder")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        if name.is_empty() {
            let title = info.get("name").and_then(|v| v.as_str()).unwrap_or("");
            if let Some(caps) = LEGACY_FOLDER_RE.captures(title) {
                name = caps[1].to_string();
            }
        }
        if name.is_empty() {
            String::new()
        } else {
            safe_name(&name, None)
        }
    }

    pub fn segment_files(&self) -> Vec<String> {
        let Ok(entries) = fs::read_dir(&self.path) else {
            return Vec::new();
        };
        let mut files: Vec<String> = entries
            .flatten()
            .filter_map(|e| {
                let name = e.file_name().to_string_lossy().to_string();
                SEGMENT_FILE_RE.is_match(&name).then_some(name)
            })
            .collect();
        files.sort();
        files
    }

    pub fn release(&mut self) {
        self.lock = None;
    }

    pub fn remove(&mut self) -> bool {
        self.release();
        for _ in 0..10 {
            let _ = fs::remove_dir_all(&self.path);
            if !self.path.exists() {
                return true;
            }
            std::thread::sleep(Duration::from_millis(300));
        }
        false
    }
}

pub fn find_leftovers(roots: &[PathBuf]) -> Vec<WorkFolder> {
    let mut seen = HashSet::new();
    let mut found = Vec::new();
    for root in roots {
        let key = root.to_string_lossy().to_lowercase();
        if !seen.insert(key) {
            continue;
        }
        let Ok(entries) = fs::read_dir(root) else {
            continue;
        };
        let mut dirs: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| {
                p.is_dir()
                    && p.file_name()
                        .map(|n| n.to_string_lossy().starts_with(TEMP_PREFIX))
                        .unwrap_or(false)
            })
            .collect();
        dirs.sort();
        for dir in dirs {
            let lock_path = dir.join(LOCK_NAME);
            if lock_path.is_file() {
                if let Ok(lock) = lock_file_exclusive(&lock_path) {
                    found.push(WorkFolder {
                        path: dir,
                        lock: Some(lock),
                    });
                }
            }
        }
    }
    found
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn safe_name_cleans_windows_reserved() {
        assert_eq!(safe_name("CON", None), "_CON");
        assert_eq!(safe_name("2026-12-25 測試: 標題?.mp4", None), "2026-12-25 測試_ 標題_");
    }

    #[test]
    fn validates_ts_and_rejects_zero_tail() {
        let dir = std::env::temp_dir().join(format!("lk_test_{}", Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        let good = dir.join("seg_000000.ts");
        let mut data = vec![0x11u8; 376];
        data[0] = 0x47;
        data[188] = 0x47;
        fs::write(&good, &data).unwrap();
        assert!(is_valid_segment(&good));

        let bad = dir.join("seg_000001.ts");
        let mut bad_data = data.clone();
        bad_data.extend([0u8; 188]);
        fs::write(&bad, &bad_data).unwrap();
        assert!(!is_valid_segment(&bad));

        let _ = fs::remove_dir_all(&dir);
    }
}
