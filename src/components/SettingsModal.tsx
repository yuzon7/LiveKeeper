import React, { useState } from "react";
import { open } from "@tauri-apps/plugin-dialog";
import { FolderOpen, Settings as SettingsIcon, X } from "lucide-react";
import { api } from "../api";
import type { PublicSettings } from "../types";

interface Props {
  settings: PublicSettings;
  onClose: () => void;
}

export const SettingsModal: React.FC<Props> = ({ settings, onClose }) => {
  const [saveDir, setSaveDir] = useState(settings.save_dir);
  const [tempDir, setTempDir] = useState(settings.temp_dir);
  const [workers, setWorkers] = useState(settings.workers);
  const [limitMode, setLimitMode] = useState(settings.limit_mode);
  const [limitMb, setLimitMb] = useState(settings.limit_mb);
  const [byChannel, setByChannel] = useState(settings.by_channel);
  const [theme, setTheme] = useState(settings.theme);
  const [notifyMode, setNotifyMode] = useState(settings.notify_mode);
  const [autostart, setAutostart] = useState(settings.autostart);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const pickFolder = async (setter: (v: string) => void, defaultPath?: string) => {
    const selected = await open({
      directory: true,
      multiple: false,
      defaultPath: defaultPath || undefined,
    });
    if (typeof selected === "string" && selected) {
      setter(selected);
    }
  };

  const handleSave = async () => {
    setSaving(true);
    setError("");
    try {
      await api.updateSettings({
        save_dir: saveDir.trim(),
        temp_dir: tempDir.trim(),
        workers: Number(workers) || 16,
        limit_mode: limitMode,
        limit_mb: Number(limitMb) || 3.0,
        by_channel: byChannel,
        theme,
        notify_mode: notifyMode,
        autostart,
      });
      onClose();
    } catch (e) {
      setError(String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4">
      <div
        className="w-full max-w-lg rounded-lg border shadow-2xl"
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
            <SettingsIcon size={16} />
            <span>偏好設定</span>
          </div>
          <button
            onClick={onClose}
            className="rounded p-1 hover:opacity-80"
            style={{ color: "var(--text-hint)" }}
          >
            <X size={16} />
          </button>
        </div>

        <div className="max-h-[70vh] space-y-3 overflow-y-auto p-4 text-xs">
          <div className="space-y-1">
            <label className="block font-medium">影片儲存資料夾</label>
            <div className="flex gap-2">
              <input
                type="text"
                value={saveDir}
                onChange={(e) => setSaveDir(e.target.value)}
                className="flex-1 rounded border px-2.5 py-1.5 outline-none"
                style={{
                  backgroundColor: "var(--bg-field)",
                  borderColor: "var(--border-main)",
                }}
              />
              <button
                onClick={() => pickFolder(setSaveDir, saveDir)}
                className="flex items-center gap-1 rounded border px-2.5 py-1.5"
                style={{
                  backgroundColor: "var(--bg-button)",
                  borderColor: "var(--border-main)",
                }}
              >
                <FolderOpen size={14} /> 瀏覽
              </button>
            </div>
          </div>

          <div className="space-y-1">
            <label className="block font-medium">
              暫存分片位置 <span style={{ color: "var(--text-hint)" }}>(留空則自動挑選空間足夠的 SSD)</span>
            </label>
            <div className="flex gap-2">
              <input
                type="text"
                value={tempDir}
                onChange={(e) => setTempDir(e.target.value)}
                placeholder="自動選擇 SSD"
                className="flex-1 rounded border px-2.5 py-1.5 outline-none"
                style={{
                  backgroundColor: "var(--bg-field)",
                  borderColor: "var(--border-main)",
                }}
              />
              <button
                onClick={() => pickFolder(setTempDir, tempDir)}
                className="flex items-center gap-1 rounded border px-2.5 py-1.5"
                style={{
                  backgroundColor: "var(--bg-button)",
                  borderColor: "var(--border-main)",
                }}
              >
                <FolderOpen size={14} /> 瀏覽
              </button>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1">
              <label className="block font-medium">手動下載併發數 (1–64)</label>
              <input
                type="number"
                min={1}
                max={64}
                value={workers}
                onChange={(e) => setWorkers(Number(e.target.value))}
                className="w-full rounded border px-2.5 py-1.5 outline-none"
                style={{
                  backgroundColor: "var(--bg-field)",
                  borderColor: "var(--border-main)",
                }}
              />
            </div>

            <div className="space-y-1">
              <label className="block font-medium">外觀主題</label>
              <select
                value={theme}
                onChange={(e) => setTheme(e.target.value)}
                className="w-full rounded border px-2.5 py-1.5 outline-none"
                style={{
                  backgroundColor: "var(--bg-field)",
                  borderColor: "var(--border-main)",
                }}
              >
                <option value="">跟隨 Windows 系統</option>
                <option value="light">淺色</option>
                <option value="dark">深色</option>
                <option value="twitch">Twitch 紫</option>
              </select>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1">
              <label className="block font-medium">限速模式</label>
              <select
                value={limitMode}
                onChange={(e) => setLimitMode(e.target.value)}
                className="w-full rounded border px-2.5 py-1.5 outline-none"
                style={{
                  backgroundColor: "var(--bg-field)",
                  borderColor: "var(--border-main)",
                }}
              >
                <option value="game">全螢幕遊戲時自動限速</option>
                <option value="manual">全程限速</option>
                <option value="off">不限速</option>
              </select>
            </div>

            <div className="space-y-1">
              <label className="block font-medium">限速上限 (MB/s)</label>
              <input
                type="number"
                min={0.5}
                max={500}
                step={0.5}
                value={limitMb}
                disabled={limitMode === "off"}
                onChange={(e) => setLimitMb(Number(e.target.value))}
                className="w-full rounded border px-2.5 py-1.5 outline-none disabled:opacity-50"
                style={{
                  backgroundColor: "var(--bg-field)",
                  borderColor: "var(--border-main)",
                }}
              />
            </div>
          </div>

          <div className="space-y-1">
            <label className="block font-medium">通知分級</label>
            <select
              value={notifyMode}
              onChange={(e) => setNotifyMode(e.target.value)}
              className="w-full rounded border px-2.5 py-1.5 outline-none"
              style={{
                backgroundColor: "var(--bg-field)",
                borderColor: "var(--border-main)",
              }}
            >
              <option value="errors">僅重要錯誤與空間警告（預設）</option>
              <option value="all">全部通知（含下載完成與開台錄製）</option>
              <option value="off">關閉所有通知</option>
            </select>
          </div>

          <div className="space-y-2 pt-1">
            <label className="flex cursor-pointer items-center gap-2">
              <input
                type="checkbox"
                checked={byChannel}
                onChange={(e) => setByChannel(e.target.checked)}
              />
              <span>依實況主名稱自動建立分類資料夾</span>
            </label>
            <label className="flex cursor-pointer items-center gap-2">
              <input
                type="checkbox"
                checked={autostart}
                onChange={(e) => setAutostart(e.target.checked)}
              />
              <span>開機時自動在背景啟動（免系統管理員權限）</span>
            </label>
          </div>

          {error && (
            <div className="rounded border px-3 py-2" style={{ borderColor: "var(--bad)", color: "var(--bad)" }}>
              {error}
            </div>
          )}
        </div>

        <div
          className="flex justify-end gap-2 border-t px-4 py-3"
          style={{ borderColor: "var(--border-main)" }}
        >
          <button
            onClick={onClose}
            className="rounded border px-3 py-1.5 text-xs"
            style={{
              backgroundColor: "var(--bg-button)",
              borderColor: "var(--border-main)",
            }}
          >
            取消
          </button>
          <button
            onClick={handleSave}
            disabled={saving}
            className="rounded px-4 py-1.5 text-xs font-medium disabled:opacity-50"
            style={{
              backgroundColor: "var(--accent)",
              color: "var(--accent-text)",
            }}
          >
            {saving ? "儲存中…" : "儲存設定"}
          </button>
        </div>
      </div>
    </div>
  );
};
