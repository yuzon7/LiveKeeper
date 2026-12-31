import React, { useEffect, useState } from "react";
import { Volume2, VolumeX } from "lucide-react";
import { api, formatBytes, formatDuration } from "../api";
import type { JobDetails, JobView } from "../types";

const panel = { backgroundColor: "var(--bg-field)", borderColor: "var(--border-main)" };

const Ranges: React.FC<{ ranges: [number, number][] }> = ({ ranges }) => (
  <div className="max-h-24 overflow-y-auto pl-5 text-[11px] opacity-90">
    {ranges.map(([start, end]) => (
      <div key={start}>
        {formatDuration(start)} – {formatDuration(end)}
      </div>
    ))}
  </div>
);

/** 影片資訊與消音修復報告，供確認視窗與報告視窗共用。 */
export const JobReport: React.FC<{ job: JobView }> = ({ job }) => {
  const [details, setDetails] = useState<JobDetails | null>(null);
  const report = job.report;

  useEffect(() => {
    let current = true;
    api
      .jobDetails(job.id)
      .then((d) => current && setDetails(d))
      .catch(() => {});
    return () => {
      current = false;
    };
  }, [job.id, job.state]);

  const free = details?.free_bytes ?? null;
  const shortage = job.state !== "done" && free !== null && report !== null && free <= report.bytes;

  return (
    <>
      <div className="grid grid-cols-2 gap-2 rounded border p-3" style={panel}>
        <div>
          <span style={{ color: "var(--text-hint)" }}>畫質：</span>
          <span className="font-medium">{job.quality || "來源畫質"}</span>
        </div>
        <div>
          <span style={{ color: "var(--text-hint)" }}>影片長度：</span>
          <span className="font-medium">{formatDuration(job.duration_seconds)}</span>
        </div>
        <div>
          <span style={{ color: "var(--text-hint)" }}>總片段數：</span>
          <span className="font-medium">{report?.total ?? job.stats.total} 片</span>
        </div>
        <div>
          <span style={{ color: "var(--text-hint)" }}>預估大小：</span>
          <span className="font-medium">{report && report.bytes > 0 ? formatBytes(report.bytes) : "未知"}</span>
        </div>
        {details && (
          <>
            <div className="col-span-2 break-all">
              <span style={{ color: "var(--text-hint)" }}>存放資料夾：</span>
              <span className="font-medium">{details.directory}</span>
            </div>
            <div className="col-span-2" style={{ color: shortage || free === null ? "var(--bad)" : undefined }}>
              {free === null
                ? "儲存位置目前無法使用，請確認磁碟已接上。"
                : `儲存磁碟剩餘：${formatBytes(free)}${shortage ? "，空間不足，封裝會失敗" : ""}`}
            </div>
          </>
        )}
        {job.live && (
          <div className="col-span-2" style={{ color: "var(--good)" }}>
            正在直播：會從開台第一秒抓起，並持續錄到關台。
          </div>
        )}
      </div>

      {report && (
        <div className="space-y-1.5 rounded border p-3" style={panel}>
          {report.marked === 0 && report.locked_count === 0 ? (
            <div className="flex items-center gap-1.5" style={{ color: "var(--good)" }}>
              <Volume2 size={14} />
              <span>沒有任何消音片段。</span>
            </div>
          ) : (
            <div className="flex items-center gap-1.5" style={{ color: "var(--good)" }}>
              <Volume2 size={14} />
              <span>
                消音標記 {report.marked} 片，成功找回原音 {report.recovered} 片 ({report.percent.toFixed(1)}%)
              </span>
            </div>
          )}
          {report.locked_count > 0 && (
            <div className="space-y-1" style={{ color: "var(--bad)" }}>
              <div className="flex items-center gap-1.5">
                <VolumeX size={14} />
                <span>{report.locked_count} 片無法還原，將使用消音版：</span>
              </div>
              <Ranges ranges={report.locked_ranges} />
              <div className="text-[11px]" style={{ color: "var(--text-hint)" }}>
                這些片段的原音已被 Twitch 鎖住。使用「開台自動錄」在關台前錄下，就能避免。
              </div>
            </div>
          )}
          {details && details.late_muted_count > 0 && (
            <div className="space-y-1" style={{ color: "var(--bad)" }}>
              <div>下載途中改用消音版 {details.late_muted_count} 片：</div>
              <Ranges ranges={details.late_muted_ranges} />
            </div>
          )}
          {report.unknown > 0 && (
            <div style={{ color: "var(--text-hint)" }}>{report.unknown} 片因逾時無法確認，下載時會再試。</div>
          )}
          {report.missing_count > 0 && (
            <div className="space-y-1" style={{ color: "var(--bad)" }}>
              <div>{report.missing_count} 片連消音版都不存在，影片會略過這些時段：</div>
              <Ranges ranges={report.missing_ranges} />
            </div>
          )}
        </div>
      )}
    </>
  );
};
