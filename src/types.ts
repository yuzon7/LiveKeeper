export type JobState =
  | "waiting"
  | "analyzing"
  | "confirm"
  | "running"
  | "packaging"
  | "paused"
  | "done"
  | "error";

export interface Streamer {
  login: string;
  name: string;
  record: boolean;
  vod: boolean;
  since: string;
}

export interface PublicSettings {
  save_dir: string;
  temp_dir: string;
  workers: number;
  limit_mode: "game" | "manual" | "off" | string;
  limit_mb: number;
  watching: boolean;
  by_channel: boolean;
  theme: "" | "light" | "dark" | "twitch" | string;
  notify_mode: "errors" | "all" | "off" | string;
  has_auth_token: boolean;
  autostart: boolean;
  system_dark: boolean;
  streamers: Streamer[];
}

export interface Stats {
  bytes: number;
  percent: number;
  speed: number;
  eta: number;
  done: number;
  total: number;
  seconds: number;
}

export interface ReportSummary {
  total: number;
  marked: number;
  recovered: number;
  locked_count: number;
  locked_ranges: [number, number][];
  missing_count: number;
  missing_ranges: [number, number][];
  unknown: number;
  bytes: number;
  percent: number;
}

export interface JobView {
  id: number;
  source: string;
  auto: boolean;
  video_id: string;
  name: string;
  state: JobState;
  message: string;
  live: boolean;
  stream_kind: string;
  folder: string;
  quality: string;
  duration_seconds: number;
  stats: Stats;
  report: ReportSummary | null;
  output: string;
  leftover: boolean;
  need_reanalyze: boolean;
  notice: string;
  auth_needed: boolean;
  /** 有暫存分片可以續傳或合併，刪除任務會一併刪掉。 */
  has_work: boolean;
}

export interface JobDetails {
  directory: string;
  /** null 表示儲存位置目前無法使用。 */
  free_bytes: number | null;
  late_muted_count: number;
  late_muted_ranges: [number, number][];
}

export interface AppStateSnapshot {
  settings: PublicSettings;
  jobs: JobView[];
  status: Record<string, string>;
  watch_error: string;
  game_playing: boolean;
  current_limit_mb: number;
  auth_expired: boolean;
}

export interface AppEvent {
  title: string;
  body: string;
  level: "info" | "error" | string;
  job_id: number | null;
}

export interface SearchChannelResult {
  login: string;
  label: string;
  is_live: boolean;
  avatar_url: string;
}

export interface UpdateInfo {
  tag: string;
  url: string;
}

export interface SettingsPatch {
  save_dir?: string;
  temp_dir?: string;
  workers?: number;
  limit_mode?: string;
  limit_mb?: number;
  by_channel?: boolean;
  theme?: string;
  notify_mode?: string;
  autostart?: boolean;
}
