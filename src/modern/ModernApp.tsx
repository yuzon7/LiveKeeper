import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { open as openShell } from "@tauri-apps/plugin-shell";
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  FolderOpen,
  Gamepad2,
  KeyRound,
  LayoutTemplate,
  MessageSquareWarning,
  Palette,
  Power,
  Radio,
  Settings,
  Sparkles,
} from "lucide-react";
import { api } from "../api";
import { AuthModal } from "../components/AuthModal";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { ConfirmJobModal } from "../components/ConfirmJobModal";
import { ReportModal } from "../components/ReportModal";
import { JobsPage } from "./JobsPage";
import { RoomsPage } from "./RoomsPage";
import { SettingsPage } from "./SettingsPage";
import { THEME_OPTIONS, type ThemeId } from "./themes";
import { isActiveJob, isRecordingJob, useLiveKeeper } from "./useLiveKeeper";
import "./modern.css";

type Tab = "rooms" | "jobs" | "settings";

const THEME_KEY = "livekeeper.modern-theme";
const DEFAULT_THEME = "dark-sunset";

function loadTheme(): ThemeId {
  const saved = localStorage.getItem(THEME_KEY);
  return THEME_OPTIONS.some((t) => t.id === saved) ? saved! : DEFAULT_THEME;
}

function BrandIcon() {
  return (
    <span className="brand-icon brand-icon-svg" aria-hidden="true">
      <svg viewBox="0 0 256 256" width="40" height="40">
        <rect x="12" y="12" width="232" height="232" rx="52" fill="#18181b" stroke="#35353b" strokeWidth="6" />
        <path
          d="M52 152 C82 96, 118 96, 146 152 C172 204, 194 186, 206 144"
          fill="none"
          stroke="#9146ff"
          strokeWidth="26"
          strokeLinecap="round"
        />
        <circle cx="176" cy="76" r="22" fill="#ff5555" />
      </svg>
    </span>
  );
}

function ThemeOptions({ mode }: { mode: "light" | "dark" }) {
  return THEME_OPTIONS.filter((t) => t.mode === mode).map((t) => (
    <option key={t.id} value={t.id}>
      {t.name}
    </option>
  ));
}

export default function ModernApp({ onUseClassic }: { onUseClassic: () => void }) {
  const {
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
  } = useLiveKeeper();
  const [tab, setTab] = useState<Tab>("rooms");
  const [theme, setTheme] = useState<ThemeId>(loadTheme);
  const [urls, setUrls] = useState("");
  const [showAuth, setShowAuth] = useState(false);
  const [reviewId, setReviewId] = useState<number | null>(null);
  const [reportId, setReportId] = useState<number | null>(null);
  const autoOpened = useRef(new Set<number>());

  useLayoutEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  // 手動任務分析完成時自動開啟一次確認視窗
  useEffect(() => {
    if (reviewId !== null) return;
    const next = state?.jobs.find((j) => j.state === "confirm" && !autoOpened.current.has(j.id));
    if (next) {
      autoOpened.current.add(next.id);
      setReviewId(next.id);
    }
  }, [state?.jobs, reviewId]);

  // 任務已從清單消失時解除鎖定，讓下一個待確認任務能開啟
  const reviewJob = state?.jobs.find((j) => j.id === reviewId);
  useEffect(() => {
    if (state && reviewId !== null && !reviewJob) setReviewId(null);
  }, [state, reviewId, reviewJob]);

  if (!state) {
    return (
      <div className="modern">
        <div className="empty-state">正在載入 LiveKeeper…</div>
      </div>
    );
  }

  const { settings, jobs } = state;
  const reportJob = jobs.find((j) => j.id === reportId && j.report);
  const recording = jobs.filter(isRecordingJob).length;
  const pendingCount = jobs.filter((j) => isActiveJob(j) || j.state === "confirm").length;
  const tabs = [
    { id: "rooms" as const, label: "主播監看", icon: Radio, count: recording },
    { id: "jobs" as const, label: "下載任務", icon: Download, count: pendingCount },
    { id: "settings" as const, label: "系統設定", icon: Settings, count: 0 },
  ];

  return (
    <div className="modern">
      <div className="app-shell">
        <header className="app-header">
          <div className="header-left">
            <div className="brand">
              <BrandIcon />
              <div>
                <div className="brand-title">LiveKeeper</div>
                <div className="brand-sub">Twitch VOD · v{version}</div>
              </div>
            </div>
            <nav className="nav-pills" aria-label="主導覽">
              {tabs.map(({ id, label, icon: Icon, count }) => (
                <button
                  key={id}
                  type="button"
                  aria-current={tab === id ? "page" : undefined}
                  className={`nav-pill ${tab === id ? "active" : ""}`}
                  onClick={() => setTab(id)}
                >
                  <Icon size={15} />
                  {label}
                  {count > 0 && <span className="nav-count">{count}</span>}
                </button>
              ))}
            </nav>
          </div>

          <div className="header-right">
            <label className="theme-quick-wrap" title="切換配色">
              <Palette size={14} />
              <select
                className="theme-quick-select"
                aria-label="切換配色"
                value={theme}
                onChange={(e) => setTheme(e.target.value)}
              >
                <optgroup label="淺色主題">
                  <ThemeOptions mode="light" />
                </optgroup>
                <optgroup label="深色主題">
                  <ThemeOptions mode="dark" />
                </optgroup>
              </select>
            </label>
            <button type="button" className="btn btn-ghost btn-sm" onClick={onUseClassic}>
              <LayoutTemplate size={14} />
              經典介面
            </button>
            <button
              type="button"
              className="btn btn-icon-danger btn-sm"
              title="結束程式 (Ctrl+Q)"
              onClick={requestQuit}
            >
              <Power size={14} />
              結束
            </button>
          </div>
        </header>

        <main className="page-content">
          <div className="status-strip">
            <button
              type="button"
              className={`tray-pill watch-pill ${settings.watching ? "" : "off"}`}
              title={settings.watching ? "按一下暫停監看" : "按一下開始監看"}
              onClick={() => void run(() => api.toggleWatching(!settings.watching))}
            >
              {settings.watching ? "● 自動監看中" : "○ 已暫停監看"}
            </button>
            {state.game_playing && (
              <span className="info-pill" title="偵測到全螢幕程式，已套用遊戲友善模式">
                <Gamepad2 size={13} />
                遊戲中{state.current_limit_mb > 0 ? ` · 限速 ${state.current_limit_mb} MB/s` : ""}
              </span>
            )}
            {state.auth_expired && (
              <button type="button" className="info-pill bad" onClick={() => setShowAuth(true)}>
                <KeyRound size={13} />
                帳號授權已失效，請更新
              </button>
            )}
            {updateInfo && (
              <button
                type="button"
                className="info-pill action"
                onClick={() => void run(() => openShell(updateInfo.url))}
              >
                <Sparkles size={13} />
                發現新版 {updateInfo.tag}
              </button>
            )}
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              title={settings.save_dir}
              onClick={() => void run(() => api.openInExplorer(settings.save_dir))}
            >
              <FolderOpen size={14} />
              錄影目錄
            </button>
            <button type="button" className="btn btn-ghost btn-sm" onClick={() => setShowAuth(true)}>
              <KeyRound size={14} />
              帳號授權
            </button>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={() =>
                void run(() => openShell(`https://yuzon7.github.io/LiveKeeper/?v=${version}#feedback`))
              }
            >
              <MessageSquareWarning size={14} />
              回報問題
            </button>
            <span className="brand-sub" style={{ marginTop: 0 }}>
              關閉視窗會縮到系統匣繼續執行
            </span>
          </div>

          {tab === "rooms" && <RoomsPage state={state} run={run} onStopJob={stopJob} />}
          {tab === "jobs" && (
            <JobsPage
              state={state}
              urls={urls}
              onUrlsChange={setUrls}
              onReview={setReviewId}
              onReport={setReportId}
              onStopJob={stopJob}
              onDiscardJob={discardJob}
              onAuth={() => setShowAuth(true)}
              run={run}
            />
          )}
          {tab === "settings" && (
            <SettingsPage
              settings={settings}
              theme={theme}
              onThemeChange={setTheme}
              onUseClassic={onUseClassic}
              onAuth={() => setShowAuth(true)}
            />
          )}
        </main>
      </div>

      <div className="dialogs">
        {showAuth && (
          <AuthModal hasAuthToken={settings.has_auth_token} onClose={() => setShowAuth(false)} />
        )}
        {reviewJob && (
          <ConfirmJobModal
            key={reviewJob.id}
            job={reviewJob}
            waitingJobs={jobs.filter((j) => j.state === "confirm")}
            onClose={() => setReviewId(null)}
          />
        )}
        {reportJob && <ReportModal job={reportJob} onClose={() => setReportId(null)} />}
        {pending && (
          <ConfirmDialog
            title={pending.title}
            body={pending.body}
            confirmLabel={pending.confirmLabel}
            onCancel={() => setPending(null)}
            onConfirm={() => {
              setPending(null);
              void run(pending.action);
            }}
          />
        )}
        {quitAsked && (
          <ConfirmDialog
            title="確定要結束 LiveKeeper 嗎？"
            body="目前仍有進行中的下載或錄製任務。結束後已下載的分片會安全保留，下次啟動時會自動續傳。"
            confirmLabel="確定結束"
            onCancel={() => setQuitAsked(false)}
            onConfirm={() => void run(api.quitApp)}
          />
        )}
      </div>

      {toasts.length > 0 && (
        <div className="fixed bottom-5 right-5 z-50 flex w-80 flex-col gap-2" role="status">
          {toasts.map((t) => (
            <div
              key={t.id}
              className="panel-card row"
              style={{
                alignItems: "flex-start",
                padding: "12px 14px",
                borderColor: t.level === "error" ? "var(--danger)" : "var(--success)",
              }}
            >
              {t.level === "error" ? (
                <AlertTriangle size={16} color="var(--danger)" className="shrink-0" />
              ) : (
                <CheckCircle2 size={16} color="var(--success)" className="shrink-0" />
              )}
              <div style={{ minWidth: 0 }}>
                <div style={{ fontWeight: 700 }}>{t.title}</div>
                <div className="job-message" style={{ whiteSpace: "pre-line" }}>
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
