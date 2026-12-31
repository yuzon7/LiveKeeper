import { useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  Download,
  FileArchive,
  FileText,
  FolderOpen,
  KeyRound,
  ListChecks,
  Play,
  Square,
  Trash2,
} from "lucide-react";
import { api, formatBytes, formatDuration } from "../api";
import type { AppStateSnapshot, JobState, JobView } from "../types";
import { isActiveJob, isRecordingJob } from "./useLiveKeeper";

interface Props {
  state: AppStateSnapshot;
  urls: string;
  onUrlsChange: (text: string) => void;
  onReview: (jobId: number) => void;
  onReport: (jobId: number) => void;
  onStopJob: (job: JobView) => void;
  onDiscardJob: (job: JobView) => void;
  onAuth: () => void;
  run: (action: () => Promise<unknown>) => Promise<void>;
}

const STATE_LABEL: Record<JobState, string> = {
  waiting: "等待中",
  analyzing: "分析中",
  confirm: "待確認",
  running: "下載中",
  packaging: "封裝中",
  paused: "已暫停",
  done: "已完成",
  error: "錯誤",
};

function pillClass(job: JobView): string {
  if (isRecordingJob(job)) return "status-recording";
  if (job.state === "done" || job.state === "error") return `state-${job.state}`;
  return job.state === "paused" ? "state-idle" : "state-active";
}

function progressText(job: JobView): string {
  const { stats } = job;
  const speed = `${formatBytes(stats.speed)}/s`;
  if (isRecordingJob(job)) {
    return `${formatDuration(stats.seconds)} · ${formatBytes(stats.bytes)} · ${speed}`;
  }
  const eta = stats.eta > 0 ? ` · 剩餘 ${formatDuration(stats.eta)}` : "";
  return `${stats.percent.toFixed(1)}% · ${stats.done}/${stats.total} · ${speed}${eta}`;
}

export function JobsPage({
  state,
  urls,
  onUrlsChange,
  onReview,
  onReport,
  onStopJob,
  onDiscardJob,
  onAuth,
  run,
}: Props) {
  const { jobs } = state;
  const [selected, setSelected] = useState<number[]>([]);
  const [anchor, setAnchor] = useState<number | null>(null);
  const [rejected, setRejected] = useState<string[]>([]);

  const picked = selected.filter((id) => jobs.some((j) => j.id === id));

  const addUrls = () =>
    run(async () => {
      const list = urls.split(/\s+/).filter(Boolean);
      if (list.length === 0) return;
      const bad = await api.addUrls(list);
      setRejected(bad);
      onUrlsChange(bad.join("\n"));
    });

  const select = (job: JobView, e: React.MouseEvent) => {
    if (e.shiftKey && anchor !== null) {
      const ids = jobs.map((j) => j.id);
      const [a, b] = [ids.indexOf(anchor), ids.indexOf(job.id)].sort((x, y) => x - y);
      if (a >= 0) {
        setSelected(ids.slice(a, b + 1));
        return;
      }
    }
    if (e.ctrlKey || e.metaKey) {
      setSelected((prev) =>
        prev.includes(job.id) ? prev.filter((id) => id !== job.id) : [...prev, job.id]
      );
    } else {
      setSelected([job.id]);
    }
    setAnchor(job.id);
  };

  return (
    <>
      <section className="panel-card">
        <form
          className="quick-add-form"
          onSubmit={(e) => {
            e.preventDefault();
            void addUrls();
          }}
        >
          <textarea
            className="input-pill url-input"
            rows={1}
            aria-label="下載網址"
            placeholder="貼上 Twitch VOD、頻道或 .m3u8 網址，可一次貼多行"
            value={urls}
            onChange={(e) => onUrlsChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void addUrls();
              }
            }}
          />
          <button className="btn btn-primary" type="submit" disabled={!urls.trim()}>
            <Download size={15} />
            加入下載
          </button>
        </form>
        {rejected.length > 0 && (
          <div className="alert alert-error" style={{ marginTop: 10 }}>
            有 {rejected.length} 個網址無法辨識，已留在輸入框，請修正後再加入。
          </div>
        )}
      </section>

      <div className="row-between">
        <div className="section-title" style={{ marginBottom: 0 }}>
          <ListChecks size={17} />
          下載與錄製任務（{jobs.length}）
        </div>
        <div className="row">
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={picked.length === 0}
            title="先點選任務，可用 Ctrl 或 Shift 多選"
            onClick={() => void run(() => api.moveJobs(picked, -1))}
          >
            <ArrowUp size={14} />
            上移
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={picked.length === 0}
            title="先點選任務，可用 Ctrl 或 Shift 多選"
            onClick={() => void run(() => api.moveJobs(picked, 1))}
          >
            <ArrowDown size={14} />
            下移
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={!jobs.some((j) => j.state === "done")}
            title="只從清單移除，影片檔會保留"
            onClick={() => void run(api.clearDone)}
          >
            <Trash2 size={14} />
            清除已完成
          </button>
        </div>
      </div>

      {jobs.length === 0 ? (
        <div className="panel-card empty-state">目前沒有任務。貼上網址，或等實況主開台自動錄製。</div>
      ) : (
        <section className="job-list" aria-label="任務清單">
          {jobs.map((job) => {
            const active = isActiveJob(job);
            const resumable = job.state === "paused" || job.state === "error";
            const tone = job.state === "error" ? "error" : job.state === "done" ? "done" : "";
            return (
              <article
                key={job.id}
                className={`room-card job-card ${picked.includes(job.id) ? "selected" : ""}`}
                onClick={(e) => select(job, e)}
              >
                <div className="job-head">
                  <div className="room-title-row">
                    <span className={`status-pill ${pillClass(job)}`}>
                      {isRecordingJob(job) ? "錄製中" : STATE_LABEL[job.state]}
                    </span>
                    {job.auto && <span className="status-pill state-idle">自動</span>}
                    <span className="job-name">{job.name || job.source}</span>
                  </div>
                  <div className="job-actions" onClick={(e) => e.stopPropagation()}>
                    {job.state === "confirm" && (
                      <button type="button" className="btn btn-primary btn-sm" onClick={() => onReview(job.id)}>
                        檢視並確認
                      </button>
                    )}
                    {job.auth_needed && (
                      <button type="button" className="btn btn-soft btn-sm" onClick={onAuth}>
                        <KeyRound size={14} />
                        帳號授權
                      </button>
                    )}
                    {active && job.state !== "packaging" && (
                      <button
                        type="button"
                        className="btn btn-danger btn-sm"
                        onClick={() => onStopJob(job)}
                      >
                        <Square size={13} />
                        停止
                      </button>
                    )}
                    {resumable && !job.leftover && (
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        onClick={() => void run(() => api.resumeJob(job.id, false))}
                      >
                        <Play size={13} />
                        繼續
                      </button>
                    )}
                    {resumable && job.has_work && job.stats.done > 0 && (
                      <button
                        type="button"
                        className="btn btn-ghost btn-sm"
                        title="直接把目前已下載的片段合併成 MP4"
                        onClick={() => void run(() => api.resumeJob(job.id, true))}
                      >
                        <FileArchive size={14} />
                        保留合併
                      </button>
                    )}
                    {job.state === "done" && job.output && (
                      <button
                        type="button"
                        className="btn btn-ghost btn-sm"
                        onClick={() => void run(() => api.openInExplorer(job.output))}
                      >
                        <FolderOpen size={14} />
                        開啟位置
                      </button>
                    )}
                    {job.report && job.state !== "confirm" && (
                      <button type="button" className="btn btn-ghost btn-sm" onClick={() => onReport(job.id)}>
                        <FileText size={14} />
                        修復報告
                      </button>
                    )}
                    {!active && (
                      <button
                        type="button"
                        className="btn btn-icon-danger btn-sm"
                        onClick={() => onDiscardJob(job)}
                      >
                        <Trash2 size={14} />
                        移除
                      </button>
                    )}
                  </div>
                </div>

                {["running", "analyzing", "packaging"].includes(job.state) && (
                  <div>
                    <div className="meter">
                      <div style={{ width: `${Math.min(100, Math.max(0, job.stats.percent))}%` }} />
                    </div>
                    <div className="room-id-text">{progressText(job)}</div>
                  </div>
                )}

                {job.message && <div className={`job-message ${tone}`}>{job.message}</div>}
              </article>
            );
          })}
        </section>
      )}
    </>
  );
}
