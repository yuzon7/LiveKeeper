import React, { useEffect } from "react";

interface Props {
  title: string;
  body: string;
  confirmLabel: string;
  onConfirm: () => void;
  onCancel: () => void;
}

/** 無法復原或會中斷錄製的操作，執行前先詢問。 */
export const ConfirmDialog: React.FC<Props> = ({ title, body, confirmLabel, onConfirm, onCancel }) => {
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onCancel();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onCancel]);

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4">
      <div
        role="alertdialog"
        aria-label={title}
        className="w-full max-w-sm rounded-lg border p-4 shadow-2xl"
        style={{ backgroundColor: "var(--bg-window)", borderColor: "var(--border-main)" }}
      >
        <h2 className="mb-2 text-sm font-semibold">{title}</h2>
        <p className="mb-4 whitespace-pre-line break-words text-xs" style={{ color: "var(--text-hint)" }}>
          {body}
        </p>
        <div className="flex justify-end gap-2">
          <button
            autoFocus
            onClick={onCancel}
            className="rounded border px-3 py-1.5 text-xs"
            style={{ backgroundColor: "var(--bg-button)", borderColor: "var(--border-main)" }}
          >
            取消
          </button>
          <button
            onClick={onConfirm}
            className="rounded px-3 py-1.5 text-xs font-medium"
            style={{ backgroundColor: "var(--bad)", color: "var(--bg-window)" }}
          >
            {confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
};
