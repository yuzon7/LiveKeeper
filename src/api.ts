import { invoke } from "@tauri-apps/api/core";
import type {
  AppStateSnapshot,
  JobDetails,
  SearchChannelResult,
  SettingsPatch,
  UpdateInfo,
} from "./types";

export const api = {
  getState: () => invoke<AppStateSnapshot>("get_state"),
  getVersion: () => invoke<string>("get_version"),
  getUpdateInfo: () => invoke<UpdateInfo | null>("get_update_info"),
  addUrls: (urls: string[]) => invoke<string[]>("add_urls", { urls }),
  confirmJob: (jobId: number, name: string) =>
    invoke<void>("confirm_job", { jobId, name }),
  stopJob: (jobId: number) => invoke<void>("stop_job", { jobId }),
  resumeJob: (jobId: number, keepOnly: boolean) =>
    invoke<void>("resume_job", { jobId, keepOnly }),
  discardJob: (jobId: number) => invoke<boolean>("discard_job", { jobId }),
  clearDone: () => invoke<void>("clear_done"),
  jobDetails: (jobId: number) =>
    invoke<JobDetails | null>("job_details", { jobId }),
  moveJobs: (jobIds: number[], delta: -1 | 1) =>
    invoke<boolean>("move_jobs", { jobIds, delta }),
  searchChannels: (query: string) =>
    invoke<SearchChannelResult[]>("search_channels", { query }),
  addStreamer: (login: string, name: string) =>
    invoke<void>("add_streamer", { login, name }),
  updateStreamer: (login: string, record: boolean, vod: boolean) =>
    invoke<void>("update_streamer", { login, record, vod }),
  removeStreamer: (login: string) =>
    invoke<void>("remove_streamer", { login }),
  reorderStreamers: (logins: string[]) =>
    invoke<void>("reorder_streamers", { logins }),
  toggleWatching: (watching: boolean) =>
    invoke<void>("toggle_watching", { watching }),
  updateSettings: (patch: SettingsPatch) =>
    invoke<void>("update_settings", { patch }),
  verifyAuthToken: (token: string) =>
    invoke<[string, string] | null>("verify_auth_token", { token }),
  checkCurrentAuth: () => invoke<[string, string] | null>("check_current_auth"),
  saveAuthToken: (token: string) => invoke<void>("save_auth_token", { token }),
  openInExplorer: (path: string) => invoke<void>("open_in_explorer", { path }),
  quitApp: () => invoke<void>("quit_app"),
};

/** 從純文字、OAuth 前綴或整串 Cookie 中取出 auth-token。 */
export function extractAuthToken(text: string): string {
  const raw = text.trim().replace(/^["']+|["']+$/g, "");
  const cookie = /auth-token\s*=\s*([^;\s"']+)/i.exec(raw);
  return (cookie ? cookie[1] : raw)
    .replace(/^oauth\s+/i, "")
    .replace(/[;"'\s]+$/, "");
}

export function formatBytes(bytes: number): string {
  if (bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let val = bytes;
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024;
    i++;
  }
  return `${val.toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
}

export function formatDuration(seconds: number): string {
  if (!seconds || seconds < 0) return "00:00";
  const total = Math.floor(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}
