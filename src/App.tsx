import React, { useEffect, useMemo, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { open as openShell } from "@tauri-apps/plugin-shell";
import {
  ArrowDown,
  ArrowUp,
  Download,
  FolderOpen,
  Gamepad2,
  GripVertical,
  KeyRound,
  LayoutTemplate,
  Play,
  Plus,
  Power,
  Radio,
  Search,
  Settings,
  Square,
  Trash2,
  CheckCircle2,
  AlertTriangle,
  Sparkles,
  FileArchive,
  FileText,
  ListChecks,
  MessageSquareWarning,
} from "lucide-react";
import { api, formatBytes, formatDuration } from "./api";
import type {
  AppEvent,
  AppStateSnapshot,
  JobView,
  SearchChannelResult,
  UpdateInfo,
} from "./types";
import { AuthModal } from "./components/AuthModal";
import { ConfirmDialog } from "./components/ConfirmDialog";
import { ConfirmJobModal } from "./components/ConfirmJobModal";
import { ReportModal } from "./components/ReportModal";
import { SettingsModal } from "./components/SettingsModal";

const STATE_LABEL: Record<string, string> = {
  waiting: "等待中",
  analyzing: "分析中",
  confirm: "待確認",
  running: "下載中",
  packaging: "封裝中",
  paused: "已暫停",
  done: "已完成",
  error: "錯誤",
};

/** 需要使用者再次確認才執行的操作。 */
interface PendingAction {
  title: string;
  body: string;
  confirmLabel: string;
  action: () => Promise<unknown>;
}

interface Toast {
  id: number;
  title: string;
  body: string;
  level: string;
}

export default function App({ onUseModern }: { onUseModern: () => void }) {
  const [state, setState] = useState<AppStateSnapshot | null>(null);
  const [version, setVersion] = useState("2.0.0");
  const [updateInfo, setUpdateInfo] = useState<UpdateInfo | null>(null);

  // Modals
  const [showAuth, setShowAuth] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [confirmJobId, setConfirmJobId] = useState<number | null>(null);
  const [showQuitConfirm, setShowQuitConfirm] = useState(false);
  const [reportJobId, setReportJobId] = useState<number | null>(null);
  const [pendingAction, setPendingAction] = useState<PendingAction | null>(null);

  // Streamer search autocomplete
  const [searchText, setSearchText] = useState("");
  const [searchResults, setSearchResults] = useState<SearchChannelResult[]>([]);
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchIndex, setSearchIndex] = useState(-1);
  const [dragLogin, setDragLogin] = useState<string | null>(null);
  const searchBoxRef = useRef<HTMLDivElement>(null);

  // Batch URL input
  const [urlInput, setUrlInput] = useState("");

  // Task multi-select
  const [selectedJobIds, setSelectedJobIds] = useState<number[]>([]);
  const [lastClickedJobId, setLastClickedJobId] = useState<number | null>(null);

  // Toasts
  const [toasts, setToasts] = useState<Toast[]>([]);
  const toastSeq = useRef(1);
  const autoOpenedConfirm = useRef<Set<number>>(new Set());

  const pushToast = (title: string, body: string, level: string) => {
    const id = toastSeq.current++;
    setToasts((prev) => [...prev.slice(-3), { id, title, body, level }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 6000);
  };

  /** 執行後端命令，失敗時顯示原因。 */
  const run = async (action: () => Promise<unknown>) => {
    try {
      await action();
    } catch (e) {
      pushToast("操作失敗", String(e), "error");
    }
  };

  // Bootstrap state + Tauri event listeners
  useEffect(() => {
    api.getState().then(setState).catch((e) => pushToast("無法載入狀態", String(e), "error"));
    api.getVersion().then(setVersion).catch(() => {});
    api.getUpdateInfo().then(setUpdateInfo).catch(() => {});

    const unlistenState = listen<AppStateSnapshot>("state-update", (ev) => {
      setState(ev.payload);
    });
    const unlistenNotify = listen<AppEvent>("app-notification", (ev) => {
      pushToast(ev.payload.title, ev.payload.body, ev.payload.level);
    });
    const unlistenUpdate = listen<UpdateInfo>("update-available", (ev) => {
      setUpdateInfo(ev.payload);
    });
    const unlistenQuit = listen("confirm-quit", () => setShowQuitConfirm(true));

    return () => {
      unlistenState.then((f) => f());
      unlistenNotify.then((f) => f());
      unlistenUpdate.then((f) => f());
      unlistenQuit.then((f) => f());
    };
  }, []);

  // Apply theme to <html>
  useEffect(() => {
    if (!state) return;
    const raw = state.settings.theme;
    const effective = raw || (state.settings.system_dark ? "dark" : "light");
    document.documentElement.setAttribute("data-theme", effective);
  }, [state?.settings.theme, state?.settings.system_dark]);

  // 任務已從清單消失時解除鎖定，讓下一個待確認任務能開啟
  useEffect(() => {
    if (state && confirmJobId !== null && !state.jobs.some((j) => j.id === confirmJobId)) {
      setConfirmJobId(null);
    }
  }, [state?.jobs, confirmJobId]);

  // Auto-open confirm dialog once when a manual job finishes analysis
  useEffect(() => {
    if (!state) return;
    const waitingConfirm = state.jobs.find(
      (j) => j.state === "confirm" && !autoOpenedConfirm.current.has(j.id)
    );
    if (waitingConfirm && confirmJobId === null) {
      autoOpenedConfirm.current.add(waitingConfirm.id);
      setConfirmJobId(waitingConfirm.id);
    }
  }, [state?.jobs, confirmJobId]);

  // Ctrl+Q shortcut
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.ctrlKey && e.key.toLowerCase() === "q") {
        e.preventDefault();
        requestQuit();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [state]);

  // Debounced channel search
  useEffect(() => {
    const q = searchText.trim();
    // 貼上頻道網址時直接按新增即可，不需要搜尋
    if (!q || /twitch\.tv/i.test(q)) {
      setSearchResults([]);
      return;
    }
    let current = true;
    const timer = setTimeout(() => {
      api
        .searchChannels(q)
        .then((res) => {
          if (!current) return; // 已經輸入了別的文字
          setSearchResults(res);
          setSearchIndex(-1);
          setSearchOpen(true);
        })
        .catch(() => {});
    }, 260);
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [searchText]);

  // Close search dropdown on outside click
  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (searchBoxRef.current && !searchBoxRef.current.contains(e.target as Node)) {
        setSearchOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, []);

  const requestQuit = () => {
    const hasActive = state?.jobs.some((j) =>
      ["waiting", "analyzing", "running", "packaging"].includes(j.state)
    );
    if (hasActive) {
      setShowQuitConfirm(true);
    } else {
      run(api.quitApp);
    }
  };

  const handleAddStreamer = async (login: string, name = "") => {
    const clean = login.trim();
    if (!clean) return;
    try {
      await api.addStreamer(clean, name);
    } catch (e) {
      pushToast("無法新增實況主", String(e), "error");
      return;
    }
    setSearchText("");
    setSearchResults([]);
    setSearchOpen(false);
  };

  const handleAddUrls = async () => {
    const urls = urlInput
      .split(/[\r\n\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (urls.length === 0) return;
    await run(async () => {
      const rejected = await api.addUrls(urls);
      setUrlInput(rejected.join("\n"));
      if (rejected.length > 0) {
        pushToast("有網址無法辨識", `${rejected.length} 個網址沒有加入，已留在輸入框中。`, "error");
      }
    });
  };

  const handleStopJob = (job: JobView) => {
    const stop = () => api.stopJob(job.id);
    if (job.live && job.state === "running") {
      setPendingAction({
        title: "確定要停止錄製嗎？",
        body: `「${job.name || job.source}」正在直播錄製。\n停止後可再按「繼續」或「保留合併」。`,
        confirmLabel: "停止錄製",
        action: stop,
      });
    } else {
      run(stop);
    }
  };

  const handleDiscardJob = (job: JobView) => {
    const discard = () => api.discardJob(job.id);
    if (job.has_work && job.state !== "done") {
      setPendingAction({
        title: "確定要刪除已下載的分片嗎？",
        body: `「${job.name || job.source}」已下載 ${formatBytes(job.stats.bytes)}，刪除後無法復原。`,
        confirmLabel: "刪除分片",
        action: discard,
      });
    } else {
      run(discard);
    }
  };

  const handleDropStreamer = async (targetLogin: string) => {
    if (!dragLogin || dragLogin === targetLogin || !state) return;
    const logins = state.settings.streamers.map((s) => s.login);
    const from = logins.indexOf(dragLogin);
    const to = logins.indexOf(targetLogin);
    if (from < 0 || to < 0) return;
    logins.splice(from, 1);
    logins.splice(to, 0, dragLogin);
    setDragLogin(null);
    await run(() => api.reorderStreamers(logins));
  };

  const handleSelectJob = (job: JobView, e: React.MouseEvent) => {
    if (!state) return;
    if (e.shiftKey && lastClickedJobId !== null) {
      const ids = state.jobs.map((j) => j.id);
      const a = ids.indexOf(lastClickedJobId);
      const b = ids.indexOf(job.id);
      if (a >= 0 && b >= 0) {
        const [lo, hi] = a < b ? [a, b] : [b, a];
        setSelectedJobIds(ids.slice(lo, hi + 1));
        return;
      }
    }
    if (e.ctrlKey || e.metaKey) {
      setSelectedJobIds((prev) =>
        prev.includes(job.id) ? prev.filter((id) => id !== job.id) : [...prev, job.id]
      );
    } else {
      setSelectedJobIds([job.id]);
    }
    setLastClickedJobId(job.id);
  };

  const confirmJob = useMemo(
    () => state?.jobs.find((j) => j.id === confirmJobId) ?? null,
    [state?.jobs, confirmJobId]
  );

  const reportJob = state?.jobs.find((j) => j.id === reportJobId);

  if (!state) {
    return (
      <div className="flex h-full items-center justify-center text-sm" style={{ color: "var(--text-hint)" }}>
        正在載入 LiveKeeper…
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col overflow-hidden">
      {/* Header Bar */}
      <header
        className="flex shrink-0 items-center justify-between border-b px-4 py-2.5"
        style={{ borderColor: "var(--border-main)" }}
      >
        <div className="flex items-center gap-3">
          <div className="flex items-center gap-2">
            <Radio size={18} style={{ color: "var(--accent)" }} />
            <h1 className="text-base font-bold tracking-tight" style={{ color: "var(--text-title)" }}>
              LiveKeeper
            </h1>
            <span
              className="rounded px-1.5 py-0.5 text-[11px]"
              style={{
                backgroundColor: "var(--bg-button)",
                color: "var(--text-hint)",
              }}
            >
              v{version}
            </span>
          </div>

          <button
            onClick={() => run(() => api.toggleWatching(!state.settings.watching))}
            className="flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium transition"
            style={{
              borderColor: state.settings.watching ? "var(--good)" : "var(--border-main)",
              backgroundColor: "var(--bg-field)",
              color: state.settings.watching ? "var(--good)" : "var(--text-hint)",
            }}
          >
            <span
              className="h-2 w-2 rounded-full"
              style={{
                backgroundColor: state.settings.watching ? "var(--good)" : "var(--text-hint)",
              }}
            />
            {state.settings.watching ? "自動監看中" : "已暫停監看"}
          </button>

          {state.game_playing && (
            <span
              className="flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px]"
              style={{
                backgroundColor: "var(--bg-field)",
                color: "var(--text-hint)",
              }}
              title="偵測到全螢幕程式，已套用遊戲友善模式"
            >
              <Gamepad2 size={13} />
              遊戲中{state.current_limit_mb > 0 ? ` · 限速 ${state.current_limit_mb} MB/s` : ""}
            </span>
          )}

          {updateInfo && (
            <button
              onClick={() => run(() => openShell(updateInfo.url))}
              className="flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-medium"
              style={{
                backgroundColor: "var(--accent)",
                color: "var(--accent-text)",
              }}
            >
              <Sparkles size={12} />
              發現新版 {updateInfo.tag}
            </button>
          )}
        </div>

        <div className="flex items-center gap-2">
          <button
            onClick={() => setShowAuth(true)}
            className="flex items-center gap-1.5 rounded border px-2.5 py-1.5 text-xs hover:opacity-90"
            style={{
              backgroundColor: "var(--bg-button)",
              borderColor: state.auth_expired
                ? "var(--bad)"
                : state.settings.has_auth_token
                  ? "var(--good)"
                  : "var(--border-main)",
              color: state.auth_expired ? "var(--bad)" : undefined,
            }}
          >
            <KeyRound size={14} style={{ color: state.settings.has_auth_token && !state.auth_expired ? "var(--good)" : undefined }} />
            {state.auth_expired ? "授權已過期" : "帳號授權"}
          </button>
          <button
            onClick={() => setShowSettings(true)}
            className="flex items-center gap-1.5 rounded border px-2.5 py-1.5 text-xs hover:opacity-90"
            style={{
              backgroundColor: "var(--bg-button)",
              borderColor: "var(--border-main)",
            }}
          >
            <Settings size={14} />
            設定
          </button>
          <button
            onClick={onUseModern}
            className="flex items-center gap-1.5 rounded border px-2.5 py-1.5 text-xs hover:opacity-90"
            style={{
              backgroundColor: "var(--bg-button)",
              borderColor: "var(--border-main)",
            }}
          >
            <LayoutTemplate size={14} />
            新版介面
          </button>
          <button
            onClick={requestQuit}
            title="結束程式 (Ctrl+Q)"
            className="flex items-center gap-1 rounded border px-2.5 py-1.5 text-xs hover:opacity-90"
            style={{
              backgroundColor: "var(--bg-button)",
              borderColor: "var(--border-main)",
              color: "var(--bad)",
            }}
          >
            <Power size={14} />
            結束
          </button>
        </div>
      </header>

      {/* Main Content */}
      <main className="flex min-h-0 flex-1 flex-col gap-3 p-3.5">
        {/* Section 1: Streamer Watchlist */}
        <section
          className="flex max-h-[38%] min-h-[155px] flex-col rounded-lg border"
          style={{
            backgroundColor: "var(--bg-field)",
            borderColor: "var(--border-main)",
          }}
        >
          <div
            className="flex shrink-0 items-center justify-between gap-3 border-b px-3 py-2"
            style={{ borderColor: "var(--border-main)" }}
          >
            <div className="flex items-center gap-2">
              <span className="font-semibold">自動監看清單</span>
              <span className="text-[11px]" style={{ color: "var(--text-hint)" }}>
                ({state.settings.streamers.length} 位實況主 · 可拖曳排序)
              </span>
              {state.watch_error && (
                <span className="text-[11px]" style={{ color: "var(--bad)" }}>
                  {state.watch_error}
                </span>
              )}
            </div>

            <div ref={searchBoxRef} className="relative flex w-72 items-center gap-1.5">
              <div
                className="flex flex-1 items-center gap-1.5 rounded border px-2 py-1"
                style={{
                  backgroundColor: "var(--bg-window)",
                  borderColor: "var(--border-main)",
                }}
              >
                <Search size={13} style={{ color: "var(--text-hint)" }} />
                <input
                  type="text"
                  value={searchText}
                  onChange={(e) => setSearchText(e.target.value)}
                  onFocus={() => searchResults.length > 0 && setSearchOpen(true)}
                  onKeyDown={(e) => {
                    if (e.nativeEvent.isComposing) return; // 中日韓輸入法選字中
                    const open = searchOpen && searchResults.length > 0;
                    if (open && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
                      e.preventDefault();
                      const step = e.key === "ArrowDown" ? 1 : -1;
                      setSearchIndex((i) => Math.min(searchResults.length - 1, Math.max(-1, i + step)));
                    } else if (e.key === "Escape") {
                      setSearchOpen(false);
                    } else if (e.key === "Enter") {
                      const picked = open ? searchResults[searchIndex] : undefined;
                      if (picked) handleAddStreamer(picked.login, picked.label);
                      else handleAddStreamer(searchText);
                    }
                  }}
                  placeholder="搜尋實況主 (中/日/韓/英) 或輸入帳號…"
                  className="w-full bg-transparent text-xs outline-none"
                />
              </div>
              <button
                onClick={() => handleAddStreamer(searchText.trim())}
                className="flex items-center gap-1 rounded px-2.5 py-1 text-xs font-medium"
                style={{
                  backgroundColor: "var(--accent)",
                  color: "var(--accent-text)",
                }}
              >
                <Plus size={13} /> 新增
              </button>

              {searchOpen && searchResults.length > 0 && (
                <div
                  className="absolute left-0 right-0 top-full z-30 mt-1 overflow-hidden rounded-md border shadow-xl"
                  style={{
                    backgroundColor: "var(--bg-field)",
                    borderColor: "var(--border-main)",
                  }}
                >
                  {searchResults.map((ch, i) => (
                    <button
                      key={ch.login}
                      onClick={() => handleAddStreamer(ch.login, ch.label)}
                      className="flex w-full items-center gap-2.5 px-3 py-2 text-left text-xs transition hover:opacity-90"
                      style={{ backgroundColor: i === searchIndex ? "var(--bg-hover)" : "var(--bg-field)" }}
                      onMouseEnter={() => setSearchIndex(i)}
                    >
                      {ch.avatar_url ? (
                        <img
                          src={ch.avatar_url}
                          alt=""
                          className="h-6 w-6 rounded-full object-cover"
                        />
                      ) : (
                        <div className="h-6 w-6 rounded-full bg-neutral-500/30" />
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-medium">{ch.label}</div>
                        <div className="truncate text-[11px]" style={{ color: "var(--text-hint)" }}>
                          @{ch.login}
                        </div>
                      </div>
                      {ch.is_live && (
                        <span className="rounded bg-red-600 px-1.5 py-0.5 text-[10px] font-semibold text-white">
                          LIVE
                        </span>
                      )}
                    </button>
                  ))}
                </div>
              )}
            </div>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto">
            {state.settings.streamers.length === 0 ? (
              <div
                className="flex h-full items-center justify-center py-6 text-xs"
                style={{ color: "var(--text-hint)" }}
              >
                尚未新增監看實況主，可在右上方搜尋並加入。
              </div>
            ) : (
              <table className="w-full border-collapse text-xs">
                <thead>
                  <tr
                    className="sticky top-0 border-b text-left"
                    style={{
                      backgroundColor: "var(--bg-button)",
                      borderColor: "var(--border-main)",
                      color: "var(--text-hint)",
                    }}
                  >
                    <th className="w-7 px-2 py-1.5"></th>
                    <th className="px-2 py-1.5">實況主</th>
                    <th className="px-2 py-1.5">狀態</th>
                    <th className="w-24 px-2 py-1.5 text-center">開台自動錄</th>
                    <th className="w-24 px-2 py-1.5 text-center">自動抓 VOD</th>
                    <th className="w-16 px-2 py-1.5 text-right">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {state.settings.streamers.map((st) => {
                    const statusText = state.status[st.login] || "等待查詢…";
                    const isOnline = statusText.startsWith("●");
                    return (
                      <tr
                        key={st.login}
                        draggable
                        onDragStart={() => setDragLogin(st.login)}
                        onDragOver={(e) => e.preventDefault()}
                        onDrop={() => handleDropStreamer(st.login)}
                        className="border-b transition"
                        style={{ borderColor: "var(--border-main)" }}
                      >
                        <td className="cursor-grab px-2 py-1.5" style={{ color: "var(--text-hint)" }}>
                          <GripVertical size={13} />
                        </td>
                        <td className="px-2 py-1.5 font-medium">
                          {st.name || st.login}{" "}
                          <span className="text-[11px] font-normal" style={{ color: "var(--text-hint)" }}>
                            ({st.login})
                          </span>
                        </td>
                        <td
                          className="px-2 py-1.5"
                          style={{ color: isOnline ? "var(--good)" : "var(--text-hint)" }}
                        >
                          {statusText}
                        </td>
                        <td className="px-2 py-1.5 text-center">
                          <input
                            type="checkbox"
                            checked={st.record}
                            onChange={(e) =>
                              run(() => api.updateStreamer(st.login, e.target.checked, st.vod))
                            }
                          />
                        </td>
                        <td className="px-2 py-1.5 text-center">
                          <input
                            type="checkbox"
                            checked={st.vod}
                            onChange={(e) =>
                              run(() => api.updateStreamer(st.login, st.record, e.target.checked))
                            }
                          />
                        </td>
                        <td className="px-2 py-1.5 text-right">
                          <button
                            onClick={() => run(() => api.removeStreamer(st.login))}
                            className="rounded p-1 hover:opacity-80"
                            style={{ color: "var(--bad)" }}
                            title="移除實況主"
                          >
                            <Trash2 size={13} />
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </div>
        </section>

        {/* Section 2: Manual Batch URL Bar */}
        <section
          className="flex shrink-0 items-center gap-2 rounded-lg border p-2.5"
          style={{
            backgroundColor: "var(--bg-field)",
            borderColor: "var(--border-main)",
          }}
        >
          <Download size={15} style={{ color: "var(--accent)" }} className="shrink-0" />
          <textarea
            rows={1}
            value={urlInput}
            onChange={(e) => setUrlInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                handleAddUrls();
              }
            }}
            placeholder="貼上 Twitch VOD 網址、實況主頻道網址或 .m3u8 網址（支援多行一次批次貼上）…"
            className="max-h-20 flex-1 resize-none bg-transparent text-xs outline-none"
          />
          <button
            onClick={handleAddUrls}
            className="shrink-0 rounded px-3.5 py-1.5 text-xs font-medium"
            style={{
              backgroundColor: "var(--accent)",
              color: "var(--accent-text)",
            }}
          >
            加入下載
          </button>
        </section>

        {/* Section 3: Task Queue */}
        <section
          className="flex min-h-0 flex-1 flex-col rounded-lg border"
          style={{
            backgroundColor: "var(--bg-field)",
            borderColor: "var(--border-main)",
          }}
        >
          <div
            className="flex shrink-0 items-center justify-between border-b px-3 py-2"
            style={{ borderColor: "var(--border-main)" }}
          >
            <div className="flex items-center gap-2">
              <span className="font-semibold">下載與錄製任務</span>
              <span className="text-[11px]" style={{ color: "var(--text-hint)" }}>
                ({state.jobs.length} 個任務 · 支援 Ctrl/Shift 多選與佇列調整)
              </span>
            </div>
            <div className="flex items-center gap-1.5">
              <button
                disabled={selectedJobIds.length === 0}
                onClick={() => run(() => api.moveJobs(selectedJobIds, -1))}
                className="flex items-center gap-1 rounded border px-2 py-1 text-xs disabled:opacity-40"
                style={{
                  backgroundColor: "var(--bg-button)",
                  borderColor: "var(--border-main)",
                }}
              >
                <ArrowUp size={12} /> 上移
              </button>
              <button
                disabled={selectedJobIds.length === 0}
                onClick={() => run(() => api.moveJobs(selectedJobIds, 1))}
                className="flex items-center gap-1 rounded border px-2 py-1 text-xs disabled:opacity-40"
                style={{
                  backgroundColor: "var(--bg-button)",
                  borderColor: "var(--border-main)",
                }}
              >
                <ArrowDown size={12} /> 下移
              </button>
              <button
                disabled={!state.jobs.some((j) => j.state === "done")}
                onClick={() => run(api.clearDone)}
                title="只從清單移除，不會刪除影片"
                className="flex items-center gap-1 rounded border px-2 py-1 text-xs disabled:opacity-40"
                style={{
                  backgroundColor: "var(--bg-button)",
                  borderColor: "var(--border-main)",
                }}
              >
                <ListChecks size={12} /> 清除已完成
              </button>
            </div>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto">
            {state.jobs.length === 0 ? (
              <div
                className="flex h-full items-center justify-center py-8 text-xs"
                style={{ color: "var(--text-hint)" }}
              >
                目前沒有進行中或歷史任務。
              </div>
            ) : (
              <div className="divide-y" style={{ borderColor: "var(--border-main)" }}>
                {state.jobs.map((job) => {
                  const selected = selectedJobIds.includes(job.id);
                  const isActive = ["waiting", "analyzing", "running", "packaging"].includes(job.state);
                  const canResume = job.state === "paused" || job.state === "error";
                  return (
                    <div
                      key={job.id}
                      onClick={(e) => handleSelectJob(job, e)}
                      className="flex items-center gap-3 px-3 py-2.5 text-xs transition"
                      style={{
                        backgroundColor: selected ? "var(--bg-row)" : "transparent",
                        borderColor: "var(--border-main)",
                      }}
                    >
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex items-center gap-2">
                          <span
                            className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold"
                            style={{
                              backgroundColor:
                                job.state === "done"
                                  ? "var(--good)"
                                  : job.state === "error"
                                    ? "var(--bad)"
                                    : "var(--accent)",
                              color: "#ffffff",
                            }}
                          >
                            {job.live && job.state === "running"
                              ? "錄製中"
                              : STATE_LABEL[job.state] || job.state}
                          </span>
                          {job.auto && (
                            <span
                              className="shrink-0 rounded border px-1 py-0.2 text-[10px]"
                              style={{
                                borderColor: "var(--border-main)",
                                color: "var(--text-hint)",
                              }}
                            >
                              自動
                            </span>
                          )}
                          <span className="truncate font-medium">
                            {job.name || job.source}
                          </span>
                        </div>

                        {/* Progress bar for active states */}
                        {(job.state === "running" ||
                          job.state === "analyzing" ||
                          job.state === "packaging") && (
                          <div className="flex items-center gap-2">
                            <div
                              className="h-1.5 flex-1 overflow-hidden rounded-full"
                              style={{ backgroundColor: "var(--border-main)" }}
                            >
                              <div
                                className="h-full transition-all"
                                style={{
                                  width: `${Math.min(100, Math.max(0, job.stats.percent))}%`,
                                  backgroundColor: "var(--accent)",
                                }}
                              />
                            </div>
                            <span className="shrink-0 text-[11px] tabular-nums" style={{ color: "var(--text-hint)" }}>
                              {job.live && job.state === "running"
                                ? `${formatDuration(job.stats.seconds)} · ${formatBytes(job.stats.bytes)} · ${formatBytes(job.stats.speed)}/s`
                                : `${job.stats.percent.toFixed(1)}% · ${job.stats.done}/${job.stats.total} · ${formatBytes(job.stats.speed)}/s${job.stats.eta > 0 ? ` · 剩餘 ${formatDuration(job.stats.eta)}` : ""}`}
                            </span>
                          </div>
                        )}

                        {job.message && (
                          <div
                            className="truncate text-[11px]"
                            style={{
                              color:
                                job.state === "error"
                                  ? "var(--bad)"
                                  : job.state === "done"
                                    ? "var(--good)"
                                    : "var(--text-hint)",
                            }}
                            title={job.message}
                          >
                            {job.message}
                          </div>
                        )}
                      </div>

                      {/* Row actions */}
                      <div
                        className="flex shrink-0 items-center gap-1.5"
                        onClick={(e) => e.stopPropagation()}
                      >
                        {job.state === "confirm" && (
                          <button
                            onClick={() => setConfirmJobId(job.id)}
                            className="rounded px-2.5 py-1 text-xs font-medium"
                            style={{
                              backgroundColor: "var(--accent)",
                              color: "var(--accent-text)",
                            }}
                          >
                            檢視並確認
                          </button>
                        )}
                        {job.auth_needed && (
                          <button
                            onClick={() => setShowAuth(true)}
                            className="flex items-center gap-1 rounded border px-2 py-1 text-xs"
                            style={{
                              backgroundColor: "var(--bg-button)",
                              borderColor: "var(--accent)",
                              color: "var(--accent)",
                            }}
                          >
                            <KeyRound size={12} /> 帳號授權
                          </button>
                        )}
                        {isActive && job.state !== "packaging" && (
                          <button
                            onClick={() => handleStopJob(job)}
                            className="flex items-center gap-1 rounded border px-2 py-1 text-xs"
                            style={{
                              backgroundColor: "var(--bg-button)",
                              borderColor: "var(--border-main)",
                            }}
                          >
                            <Square size={11} /> 停止
                          </button>
                        )}
                        {canResume && !job.leftover && (
                          <button
                            onClick={() => run(() => api.resumeJob(job.id, false))}
                            className="flex items-center gap-1 rounded px-2 py-1 text-xs font-medium"
                            style={{
                              backgroundColor: "var(--accent)",
                              color: "var(--accent-text)",
                            }}
                          >
                            <Play size={11} /> 繼續
                          </button>
                        )}
                        {canResume && job.has_work && job.stats.done > 0 && (
                          <button
                            onClick={() => run(() => api.resumeJob(job.id, true))}
                            className="flex items-center gap-1 rounded border px-2 py-1 text-xs"
                            style={{
                              backgroundColor: "var(--bg-button)",
                              borderColor: "var(--border-main)",
                            }}
                            title="直接把目前已下載的片段合併成 MP4"
                          >
                            <FileArchive size={12} /> 保留合併
                          </button>
                        )}
                        {job.state === "done" && job.output && (
                          <button
                            onClick={() => run(() => api.openInExplorer(job.output))}
                            className="flex items-center gap-1 rounded border px-2 py-1 text-xs"
                            style={{
                              backgroundColor: "var(--bg-button)",
                              borderColor: "var(--border-main)",
                            }}
                          >
                            <FolderOpen size={12} /> 開啟位置
                          </button>
                        )}
                        {job.report && job.state !== "confirm" && (
                          <button
                            onClick={() => setReportJobId(job.id)}
                            className="flex items-center gap-1 rounded border px-2 py-1 text-xs"
                            style={{
                              backgroundColor: "var(--bg-button)",
                              borderColor: "var(--border-main)",
                            }}
                          >
                            <FileText size={12} /> 修復報告
                          </button>
                        )}
                        {!isActive && (
                          <button
                            onClick={() => handleDiscardJob(job)}
                            className="rounded p-1 hover:opacity-80"
                            style={{ color: "var(--bad)" }}
                            title="移除任務"
                          >
                            <Trash2 size={13} />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </section>
      </main>

      {/* Footer Status Bar */}
      <footer
        className="flex shrink-0 items-center justify-between border-t px-4 py-1.5 text-[11px]"
        style={{
          borderColor: "var(--border-main)",
          color: "var(--text-hint)",
        }}
      >
        <div className="flex items-center gap-3 truncate">
          <button
            onClick={() => run(() => api.openInExplorer(state.settings.save_dir))}
            className="flex items-center gap-1 hover:underline"
          >
            <FolderOpen size={12} />
            儲存位置：{state.settings.save_dir}
          </button>
          <button
            onClick={() =>
              run(() => openShell(`https://yuzon7.github.io/LiveKeeper/?v=${version}#feedback`))
            }
            className="flex shrink-0 items-center gap-1 hover:underline"
          >
            <MessageSquareWarning size={12} />
            回報問題
          </button>
        </div>
        <div>關閉視窗會縮小至系統匣背景執行 · 按 Ctrl+Q 完全結束</div>
      </footer>

      {/* Modals */}
      {showAuth && (
        <AuthModal
          hasAuthToken={state.settings.has_auth_token}
          onClose={() => setShowAuth(false)}
        />
      )}
      {showSettings && (
        <SettingsModal
          settings={state.settings}
          onClose={() => setShowSettings(false)}
        />
      )}
      {confirmJob && (
        <ConfirmJobModal
          key={confirmJob.id}
          job={confirmJob}
          waitingJobs={state.jobs.filter((j) => j.state === "confirm")}
          onClose={() => setConfirmJobId(null)}
        />
      )}

      {reportJob && <ReportModal job={reportJob} onClose={() => setReportJobId(null)} />}
      {pendingAction && (
        <ConfirmDialog
          title={pendingAction.title}
          body={pendingAction.body}
          confirmLabel={pendingAction.confirmLabel}
          onCancel={() => setPendingAction(null)}
          onConfirm={() => {
            setPendingAction(null);
            run(pendingAction.action);
          }}
        />
      )}

      {showQuitConfirm && (
        <ConfirmDialog
          title="確定要結束 LiveKeeper 嗎？"
          body="目前仍有進行中的下載或錄製任務。結束後已下載的分片會安全保留，下次啟動時會自動續傳。"
          confirmLabel="確定結束"
          onCancel={() => setShowQuitConfirm(false)}
          onConfirm={() => run(api.quitApp)}
        />
      )}

      {/* Toast Stack */}
      {toasts.length > 0 && (
        <div className="fixed bottom-10 right-4 z-50 flex w-80 flex-col gap-2">
          {toasts.map((t) => (
            <div
              key={t.id}
              className="flex items-start gap-2 rounded-md border p-3 text-xs shadow-xl"
              style={{
                backgroundColor: "var(--bg-field)",
                borderColor: t.level === "error" ? "var(--bad)" : "var(--good)",
              }}
            >
              {t.level === "error" ? (
                <AlertTriangle size={15} style={{ color: "var(--bad)" }} className="mt-0.5 shrink-0" />
              ) : (
                <CheckCircle2 size={15} style={{ color: "var(--good)" }} className="mt-0.5 shrink-0" />
              )}
              <div className="min-w-0 flex-1">
                <div className="font-semibold">{t.title}</div>
                <div className="mt-0.5 whitespace-pre-line text-[11px]" style={{ color: "var(--text-hint)" }}>
                  {t.body}
                </div>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
