import { useCallback, useEffect, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { api, formatBytes } from "../api";
import type { AppEvent, AppStateSnapshot, JobState, JobView, Streamer, UpdateInfo } from "../types";

export interface Toast {
  id: number;
  title: string;
  body: string;
  level: string;
}

/** 需要使用者再次確認才執行的操作。 */
export interface PendingAction {
  title: string;
  body: string;
  confirmLabel: string;
  action: () => Promise<unknown>;
}

const ACTIVE_STATES: JobState[] = ["waiting", "analyzing", "running", "packaging"];

export const isActiveJob = (job: JobView) => ACTIVE_STATES.includes(job.state);

export const isRecordingJob = (job: JobView) => job.live && job.state === "running";

/** 找出屬於某位實況主、仍在進行的任務。 */
export function activeJobsOf(streamer: Streamer, jobs: JobView[]): JobView[] {
  const login = streamer.login.toLowerCase();
  const names = [login, streamer.name.toLowerCase()].filter(Boolean);
  return jobs.filter((job) => {
    if (!isActiveJob(job)) return false;
    if (names.includes(job.folder.toLowerCase())) return true;
    const channel = /twitch\.tv\/([a-z0-9_]+)\/?(?:\?.*)?$/i.exec(job.source.trim());
    return channel?.[1].toLowerCase() === login;
  });
}

/** 後端狀態、事件通知與結束流程。 */
export function useLiveKeeper() {
  const [state, setState] = useState<AppStateSnapshot | null>(null);
  const [version, setVersion] = useState("");
  const [updateInfo, setUpdateInfo] = useState<UpdateInfo | null>(null);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [quitAsked, setQuitAsked] = useState(false);
  const [pending, setPending] = useState<PendingAction | null>(null);
  const toastSeq = useRef(1);

  const pushToast = useCallback((title: string, body: string, level: string) => {
    const id = toastSeq.current++;
    setToasts((prev) => [...prev.slice(-3), { id, title, body, level }]);
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), 6000);
  }, []);

  /** 執行後端命令，失敗時顯示原因。 */
  const run = useCallback(
    async (action: () => Promise<unknown>) => {
      try {
        await action();
      } catch (e) {
        pushToast("操作失敗", String(e), "error");
      }
    },
    [pushToast]
  );

  useEffect(() => {
    api.getState().then(setState).catch((e) => pushToast("無法載入狀態", String(e), "error"));
    api.getVersion().then(setVersion).catch(() => {});
    api.getUpdateInfo().then(setUpdateInfo).catch(() => {});

    const listeners = [
      listen<AppStateSnapshot>("state-update", (ev) => setState(ev.payload)),
      listen<AppEvent>("app-notification", (ev) =>
        pushToast(ev.payload.title, ev.payload.body, ev.payload.level)
      ),
      listen<UpdateInfo>("update-available", (ev) => setUpdateInfo(ev.payload)),
      listen("confirm-quit", () => setQuitAsked(true)),
    ];
    return () => listeners.forEach((l) => l.then((off) => off()));
  }, [pushToast]);

  const stopJob = (job: JobView) => {
    const stop = () => api.stopJob(job.id);
    if (!isRecordingJob(job)) {
      void run(stop);
      return;
    }
    setPending({
      title: "確定要停止錄製嗎？",
      body: `「${job.name || job.source}」正在直播錄製。\n停止後可再按「繼續」或「保留合併」。`,
      confirmLabel: "停止錄製",
      action: stop,
    });
  };

  const discardJob = (job: JobView) => {
    const discard = () => api.discardJob(job.id);
    if (!job.has_work || job.state === "done") {
      void run(discard);
      return;
    }
    setPending({
      title: "確定要刪除已下載的分片嗎？",
      body: `「${job.name || job.source}」已下載 ${formatBytes(job.stats.bytes)}，刪除後無法復原。`,
      confirmLabel: "刪除分片",
      action: discard,
    });
  };

  const hasActive = state?.jobs.some(isActiveJob) ?? false;

  const requestQuit = useCallback(() => {
    if (hasActive) setQuitAsked(true);
    else void run(api.quitApp);
  }, [hasActive, run]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.ctrlKey && e.key.toLowerCase() === "q") {
        e.preventDefault();
        requestQuit();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [requestQuit]);

  return {
    state,
    version,
    updateInfo,
    toasts,
    run,
    pending,
    setPending,
    stopJob,
    discardJob,
    quitAsked,
    setQuitAsked,
    requestQuit,
  };
}
