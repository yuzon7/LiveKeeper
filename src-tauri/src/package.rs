//! 以 ffmpeg 把分片無損封裝成 MP4，含低優先權與輸出完整性驗證。

use crate::net::HttpClient;
use crate::playlist::{Segment, SegmentState};
use crate::system;
use once_cell::sync::Lazy;
use regex::Regex;
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use thiserror::Error;
use tokio_util::sync::CancellationToken;

static OUT_TIME_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"^out_time=(\d+):(\d+):([\d.]+)").unwrap());

#[derive(Debug, Error)]
pub enum PackageError {
    #[error("{0}")]
    Failed(String),
}

/// 依序在指定目錄尋找 `ffmpeg.exe`，最後搜尋系統 PATH。
pub fn find_ffmpeg(directories: &[PathBuf]) -> Option<PathBuf> {
    for dir in directories {
        let candidate = dir.join("ffmpeg.exe");
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    if let Some(paths) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&paths) {
            let candidate = dir.join("ffmpeg.exe");
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

/// 下載 fMP4 的 init 檔。一般 .ts 清單回傳空 map。
pub async fn save_init_files(
    client: &HttpClient,
    segments: &[Segment],
    folder: &Path,
    known: &HashMap<String, String>,
) -> Result<HashMap<String, String>, PackageError> {
    let mut files = known.clone();
    let mut seen = HashSet::new();
    for seg in segments {
        if seg.init_url.is_empty() || !seen.insert(seg.init_url.clone()) || files.contains_key(&seg.init_url) {
            continue;
        }
        let mut body = None;
        for attempt in 0..4 {
            match client.get(&seg.init_url, &[], None).await {
                Ok((data, _)) => {
                    body = Some(data);
                    break;
                }
                Err(e) if attempt == 3 => {
                    return Err(PackageError::Failed(format!("無法下載 init 檔: {}", e)));
                }
                Err(_) => {}
            }
        }
        if let Some(bytes) = body {
            let name = format!("init_{}.mp4", files.len());
            fs::write(folder.join(&name), bytes)
                .map_err(|e| PackageError::Failed(format!("寫入 init 檔失敗: {}", e)))?;
            files.insert(seg.init_url.clone(), name);
        }
    }
    Ok(files)
}

pub fn write_list(
    segments: &[&Segment],
    folder: &Path,
    init_files: &HashMap<String, String>,
) -> Result<Vec<String>, PackageError> {
    let (name, args, content) = if !init_files.is_empty() {
        let longest = segments
            .iter()
            .map(|s| s.duration)
            .fold(1.0f64, f64::max)
            .ceil() as u64;
        let mut lines = vec![
            "#EXTM3U".to_string(),
            "#EXT-X-VERSION:7".to_string(),
            "#EXT-X-PLAYLIST-TYPE:VOD".to_string(),
            format!("#EXT-X-TARGETDURATION:{}", longest.max(1)),
        ];
        let mut current: Option<&str> = None;
        for seg in segments {
            if let Some(init) = init_files.get(&seg.init_url) {
                if current != Some(init.as_str()) {
                    lines.push(format!("#EXT-X-MAP:URI=\"{}\"", init));
                    current = Some(init.as_str());
                }
            }
            lines.push(format!("#EXTINF:{:.6},", seg.duration));
            lines.push(seg.file.clone());
        }
        lines.push("#EXT-X-ENDLIST".to_string());
        (
            "local.m3u8",
            vec!["-allowed_extensions".to_string(), "ALL".to_string()],
            lines.join("\n") + "\n",
        )
    } else {
        let mut lines = vec!["ffconcat version 1.0".to_string()];
        for seg in segments {
            lines.push(format!("file '{}'", seg.file));
            if seg.duration > 0.0 {
                lines.push(format!("duration {:.6}", seg.duration));
            }
        }
        (
            "concat.txt",
            vec![
                "-f".to_string(),
                "concat".to_string(),
                "-safe".to_string(),
                "0".to_string(),
            ],
            lines.join("\n") + "\n",
        )
    };

    let mut file = File::create(folder.join(name))
        .map_err(|e| PackageError::Failed(format!("無法建立輸入清單: {}", e)))?;
    file.write_all(content.as_bytes())
        .map_err(|e| PackageError::Failed(format!("無法寫入輸入清單: {}", e)))?;

    let mut full_args = args;
    full_args.push("-i".to_string());
    full_args.push(name.to_string());
    Ok(full_args)
}

/// 阻塞執行 ffmpeg 封裝（應在 `tokio::task::spawn_blocking` 中呼叫）。
#[allow(clippy::too_many_arguments)]
pub fn package_blocking<F>(
    ffmpeg: &Path,
    segments: &[Segment],
    folder: &Path,
    output: &Path,
    init_files: &HashMap<String, String>,
    background: bool,
    cancel: &CancellationToken,
    on_progress: F,
) -> Result<(), PackageError>
where
    F: Fn(f64),
{
    let mut ready: Vec<&Segment> = segments
        .iter()
        .filter(|s| s.state == SegmentState::Done)
        .collect();
    ready.sort_by_key(|s| s.index);
    if ready.is_empty() {
        return Err(PackageError::Failed("沒有任何已下載完成的片段可以封裝".to_string()));
    }

    let expected_seconds: f64 = ready.iter().map(|s| s.duration).sum();
    let seconds = expected_seconds.max(1.0);
    let input_bytes: u64 = ready
        .iter()
        .map(|s| {
            if s.size > 0 {
                s.size
            } else {
                fs::metadata(folder.join(&s.file)).map(|m| m.len()).unwrap_or(0)
            }
        })
        .sum();

    let input_args = write_list(&ready, folder, init_files)?;
    let abs_output = fs::canonicalize(output.parent().unwrap_or(Path::new(".")))
        .unwrap_or_else(|_| output.parent().unwrap_or(Path::new(".")).to_path_buf())
        .join(output.file_name().unwrap_or_default());
    let abs_output_str = abs_output.to_string_lossy();
    let clean_output = abs_output_str.strip_prefix(r"\\?\").unwrap_or(&abs_output_str);

    let err_path = folder.join(".ffmpeg_err.log");
    let err_file = File::create(&err_path)
        .map_err(|e| PackageError::Failed(format!("無法建立暫存錯誤檔: {}", e)))?;
    let err_clone = err_file
        .try_clone()
        .map_err(|e| PackageError::Failed(format!("無法複製錯誤檔句柄: {}", e)))?;

    let mut cmd = Command::new(ffmpeg);
    cmd.current_dir(folder)
        .args([
            "-y",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
        ])
        .args(&input_args)
        .args(["-c", "copy", "-bsf:a", "aac_adtstoasc", "-f", "mp4", clean_output])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(err_clone));

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| PackageError::Failed(format!("無法啟動 ffmpeg: {}", e)))?;

    #[cfg(windows)]
    if background {
        use std::os::windows::io::AsRawHandle;
        system::lower_process_priority(child.as_raw_handle());
    }

    let mut last_out_time = 0.0f64;
    let mut aborted = false;
    if let Some(stdout) = child.stdout.take() {
        let reader = BufReader::new(stdout);
        for line_res in reader.lines() {
            if cancel.is_cancelled() {
                aborted = true;
                let _ = child.kill();
                break;
            }
            if let Ok(line) = line_res {
                if let Some(caps) = OUT_TIME_RE.captures(&line) {
                    let h: f64 = caps[1].parse().unwrap_or(0.0);
                    let m: f64 = caps[2].parse().unwrap_or(0.0);
                    let s: f64 = caps[3].parse().unwrap_or(0.0);
                    let at = h * 3600.0 + m * 60.0 + s;
                    if at > last_out_time {
                        last_out_time = at;
                    }
                    on_progress((100.0 * at / seconds).min(100.0));
                }
            }
        }
    }

    let status = child
        .wait()
        .map_err(|e| PackageError::Failed(format!("等待 ffmpeg 失敗: {}", e)))?;

    let cleanup_bad_output = || {
        let _ = fs::remove_file(output);
        let _ = fs::remove_file(&err_path);
    };

    if aborted {
        cleanup_bad_output();
        return Err(PackageError::Failed("封裝已中斷，分片仍保留".to_string()));
    }

    if !status.success() || !output.is_file() {
        let mut err_text = String::new();
        if let Ok(mut f) = File::open(&err_path) {
            let _ = f.seek(SeekFrom::Start(0));
            let _ = f.read_to_string(&mut err_text);
        }
        let tail: Vec<&str> = err_text.trim().lines().rev().take(3).collect();
        let tail_str = tail.into_iter().rev().collect::<Vec<_>>().join("\n  ");
        cleanup_bad_output();
        return Err(PackageError::Failed(format!(
            "ffmpeg 封裝失敗 (代碼 {:?})\n  {}",
            status.code(),
            tail_str
        )));
    }

    let _ = fs::remove_file(&err_path);
    let output_bytes = fs::metadata(output).map(|m| m.len()).unwrap_or(0);
    if output_bytes == 0 {
        let _ = fs::remove_file(output);
        return Err(PackageError::Failed(
            "封裝成品為空檔，已保留暫存檔以免遺失影片".to_string(),
        ));
    }
    if expected_seconds >= 10.0 && last_out_time > 0.0 && last_out_time < expected_seconds * 0.80 {
        let _ = fs::remove_file(output);
        return Err(PackageError::Failed(format!(
            "封裝成品長度異常（僅 {:.1} 秒，預期約 {:.1} 秒），已保留暫存檔以免遺失影片",
            last_out_time, expected_seconds
        )));
    }
    if input_bytes >= 100_000 && (output_bytes as f64) < (input_bytes as f64) * 0.35 {
        let _ = fs::remove_file(output);
        return Err(PackageError::Failed(format!(
            "封裝成品大小異常（{} bytes，原始分片 {} bytes），已保留暫存檔以免遺失影片",
            output_bytes, input_bytes
        )));
    }

    Ok(())
}
