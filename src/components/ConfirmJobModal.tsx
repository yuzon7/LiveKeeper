import React, { useState } from "react";
import { Film, X } from "lucide-react";
import { api } from "../api";
import type { JobView } from "../types";
import { JobReport } from "./JobReport";

interface Props {
  job: JobView;
  /** 所有等待確認的任務；超過一個時可以一次全部開始。 */
  waitingJobs?: JobView[];
  onClose: () => void;
}

export const ConfirmJobModal: React.FC<Props> = ({ job, waitingJobs = [], onClose }) => {
  const [name, setName] = useState(job.name);
  const [submitting, setSubmitting] = useState(false);

  const [error, setError] = useState("");

  const submit = async (action: () => Promise<unknown>) => {
    setSubmitting(true);
    setError("");
    try {
      await action();
      onClose();
    } catch (e) {
      setError(String(e));
      setSubmitting(false);
    }
  };

  const handleConfirm = () => submit(() => api.confirmJob(job.id, name));

  const handleConfirmAll = () =>
    submit(async () => {
      await api.confirmJob(job.id, name);
      for (const other of waitingJobs) {
        if (other.id !== job.id) await api.confirmJob(other.id, other.name);
      }
    });

  const handleCancel = () => submit(() => api.discardJob(job.id));

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4">
      <div
        className="flex max-h-full w-full max-w-lg flex-col rounded-lg border shadow-2xl"
        style={{
          backgroundColor: "var(--bg-window)",
          borderColor: "var(--border-main)",
        }}
      >
        <div
          className="flex items-center justify-between border-b px-4 py-3"
          style={{ borderColor: "var(--border-main)" }}
        >
          <div className="flex items-center gap-2 font-semibold">
            <Film size={16} />
            <span>分析完成 — 確認開始下載</span>
          </div>
          <button
            onClick={onClose}
            className="rounded p-1 hover:opacity-80"
            style={{ color: "var(--text-hint)" }}
          >
            <X size={16} />
          </button>
        </div>

        <div className="space-y-3 overflow-y-auto p-4 text-xs">
          <JobReport job={job} />

          <div className="space-y-1">
            <label className="block font-medium">輸出檔名（不含 .mp4）：</label>
            <input
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !submitting) handleConfirm();
              }}
              className="w-full rounded border px-3 py-1.5 text-xs outline-none"
              style={{
                backgroundColor: "var(--bg-field)",
                borderColor: "var(--border-main)",
                color: "var(--text-main)",
              }}
            />
          </div>
          {error && <div style={{ color: "var(--bad)" }}>{error}</div>}
        </div>

        <div
          className="flex justify-end gap-2 border-t px-4 py-3"
          style={{ borderColor: "var(--border-main)" }}
        >
          {waitingJobs.length > 1 && (
            <button
              onClick={handleConfirmAll}
              disabled={submitting}
              title="其他任務使用預設檔名"
              className="mr-auto rounded border px-3 py-1.5 text-xs disabled:opacity-50"
              style={{
                backgroundColor: "var(--bg-button)",
                borderColor: "var(--border-main)",
              }}
            >
              全部開始 ({waitingJobs.length})
            </button>
          )}
          <button
            onClick={handleCancel}
            disabled={submitting}
            className="rounded border px-3 py-1.5 text-xs"
            style={{
              backgroundColor: "var(--bg-button)",
              borderColor: "var(--border-main)",
              color: "var(--bad)",
            }}
          >
            放棄任務
          </button>
          <button
            onClick={onClose}
            className="rounded border px-3 py-1.5 text-xs"
            style={{
              backgroundColor: "var(--bg-button)",
              borderColor: "var(--border-main)",
            }}
          >
            稍後決定
          </button>
          <button
            onClick={handleConfirm}
            disabled={submitting}
            className="rounded px-4 py-1.5 text-xs font-medium disabled:opacity-50"
            style={{
              backgroundColor: "var(--accent)",
              color: "var(--accent-text)",
            }}
          >
            開始下載
          </button>
        </div>
      </div>
    </div>
  );
};
