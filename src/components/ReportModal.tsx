import React from "react";
import { FileText, X } from "lucide-react";
import type { JobView } from "../types";
import { JobReport } from "./JobReport";

interface Props {
  job: JobView;
  onClose: () => void;
}

export const ReportModal: React.FC<Props> = ({ job, onClose }) => (
  <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4">
    <div
      role="dialog"
      aria-label="修復報告"
      className="flex max-h-full w-full max-w-lg flex-col rounded-lg border shadow-2xl"
      style={{ backgroundColor: "var(--bg-window)", borderColor: "var(--border-main)" }}
    >
      <div
        className="flex items-center justify-between gap-2 border-b px-4 py-3"
        style={{ borderColor: "var(--border-main)" }}
      >
        <div className="flex min-w-0 items-center gap-2 font-semibold">
          <FileText size={16} className="shrink-0" />
          <span className="truncate">修復報告 — {job.name || job.source}</span>
        </div>
        <button
          onClick={onClose}
          title="關閉"
          className="rounded p-1 hover:opacity-80"
          style={{ color: "var(--text-hint)" }}
        >
          <X size={16} />
        </button>
      </div>
      <div className="space-y-3 overflow-y-auto p-4 text-xs">
        <JobReport job={job} />
      </div>
    </div>
  </div>
);
