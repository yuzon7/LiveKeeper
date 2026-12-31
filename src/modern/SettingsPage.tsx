import { useState } from "react";
import { open } from "@tauri-apps/plugin-dialog";
import { Bell, Download, FolderOpen, KeyRound, LayoutTemplate, Palette, Save } from "lucide-react";
import { api } from "../api";
import type { PublicSettings } from "../types";
import { THEME_OPTIONS, type ThemeId } from "./themes";

interface Props {
  settings: PublicSettings;
  theme: ThemeId;
  onThemeChange: (theme: ThemeId) => void;
  onUseClassic: () => void;
  onAuth: () => void;
}

export function SettingsPage({ settings, theme, onThemeChange, onUseClassic, onAuth }: Props) {
  const [form, setForm] = useState({
    save_dir: settings.save_dir,
    temp_dir: settings.temp_dir,
    workers: settings.workers,
    limit_mode: settings.limit_mode,
    limit_mb: settings.limit_mb,
    by_channel: settings.by_channel,
    notify_mode: settings.notify_mode,
    autostart: settings.autostart,
  });
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);

  const patch = (change: Partial<typeof form>) => {
    setForm((prev) => ({ ...prev, ...change }));
    setNotice(null);
  };

  const browse = async (key: "save_dir" | "temp_dir") => {
    const picked = await open({
      directory: true,
      multiple: false,
      defaultPath: form[key] || undefined,
    });
    if (typeof picked === "string" && picked) patch({ [key]: picked });
  };

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setNotice(null);
    const { autostart, ...rest } = form;
    try {
      await api.updateSettings({
        ...rest,
        save_dir: form.save_dir.trim(),
        temp_dir: form.temp_dir.trim(),
        workers: form.workers || 16,
        limit_mb: form.limit_mb || 3,
        ...(autostart !== settings.autostart && { autostart }),
      });
      setNotice({ ok: true, text: "設定已儲存" });
    } catch (err) {
      setNotice({ ok: false, text: `儲存失敗：${String(err)}` });
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={save} style={{ display: "flex", flexDirection: "column", gap: 18 }}>
      <div className="panel-card">
        <div className="section-title">
          <LayoutTemplate size={17} />
          介面樣式
        </div>
        <div className="ui-choice">
          <button type="button" className="theme-card active" aria-pressed="true">
            <div className="theme-card-name">新版介面（使用中）</div>
            <div className="theme-card-sub">卡片式版面，13 款配色</div>
          </button>
          <button type="button" className="theme-card" aria-pressed="false" onClick={onUseClassic}>
            <div className="theme-card-name">經典介面</div>
            <div className="theme-card-sub">原本的單頁清單版面，按一下立即切換</div>
          </button>
        </div>
      </div>

      <div className="panel-card">
        <div className="section-title">
          <Palette size={17} />
          新版介面配色
        </div>
        <div className="theme-grid">
          {THEME_OPTIONS.map((item) => (
            <button
              key={item.id}
              type="button"
              aria-pressed={theme === item.id}
              className={`theme-card ${theme === item.id ? "active" : ""}`}
              onClick={() => onThemeChange(item.id)}
            >
              <div className="theme-swatches">
                {item.swatches.map((hex) => (
                  <span key={hex} className="theme-dot" style={{ backgroundColor: hex }} />
                ))}
              </div>
              <div>
                <div className="theme-card-name">{item.name}</div>
                <div className="theme-card-sub">{item.subtitle}</div>
              </div>
            </button>
          ))}
        </div>
      </div>

      <div className="panel-card">
        <div className="section-title">
          <Download size={17} />
          儲存與下載
        </div>
        <div className="form-grid">
          <label className="field field-full">
            <span className="field-label">影片儲存資料夾</span>
            <span className="row">
              <input
                className="input"
                value={form.save_dir}
                onChange={(e) => patch({ save_dir: e.target.value })}
              />
              <button type="button" className="btn btn-ghost" onClick={() => void browse("save_dir")}>
                <FolderOpen size={14} />
                瀏覽
              </button>
            </span>
          </label>
          <label className="field field-full">
            <span className="field-label">暫存分片位置（留空會自動挑選空間足夠的 SSD）</span>
            <span className="row">
              <input
                className="input"
                value={form.temp_dir}
                placeholder="自動選擇 SSD"
                onChange={(e) => patch({ temp_dir: e.target.value })}
              />
              <button type="button" className="btn btn-ghost" onClick={() => void browse("temp_dir")}>
                <FolderOpen size={14} />
                瀏覽
              </button>
            </span>
          </label>
          <label className="field">
            <span className="field-label">限速模式</span>
            <select
              className="select"
              value={form.limit_mode}
              onChange={(e) => patch({ limit_mode: e.target.value })}
            >
              <option value="game">全螢幕遊戲時自動限速</option>
              <option value="manual">全程限速</option>
              <option value="off">不限速</option>
            </select>
          </label>
          <label className="field">
            <span className="field-label">限速上限（MB/s）</span>
            <input
              className="input"
              type="number"
              min={0.5}
              max={500}
              step={0.5}
              disabled={form.limit_mode === "off"}
              value={form.limit_mb}
              onChange={(e) => patch({ limit_mb: Number(e.target.value) })}
            />
          </label>
          <label className="field">
            <span className="field-label">手動下載併發數（1–64）</span>
            <input
              className="input"
              type="number"
              min={1}
              max={64}
              value={form.workers}
              onChange={(e) => patch({ workers: Number(e.target.value) })}
            />
          </label>
          <label className="toggle-label field-full">
            <input
              type="checkbox"
              checked={form.by_channel}
              onChange={(e) => patch({ by_channel: e.target.checked })}
            />
            依實況主名稱自動建立分類資料夾
          </label>
        </div>
      </div>

      <div className="panel-card">
        <div className="section-title">
          <Bell size={17} />
          通知與啟動
        </div>
        <div className="form-grid">
          <label className="field">
            <span className="field-label">通知分級</span>
            <select
              className="select"
              value={form.notify_mode}
              onChange={(e) => patch({ notify_mode: e.target.value })}
            >
              <option value="errors">僅重要錯誤與空間警告（預設）</option>
              <option value="all">全部通知（含下載完成與開台錄製）</option>
              <option value="off">關閉所有通知</option>
            </select>
          </label>
          <label className="toggle-label field-full">
            <input
              type="checkbox"
              checked={form.autostart}
              onChange={(e) => patch({ autostart: e.target.checked })}
            />
            開機時自動在背景啟動（免系統管理員權限）
          </label>
        </div>
      </div>

      <div className="panel-card">
        <div className="row-between">
          <div className="section-title" style={{ marginBottom: 0 }}>
            <KeyRound size={17} />
            Twitch 帳號授權（{settings.has_auth_token ? "已設定" : "未設定"}）
          </div>
          <button type="button" className="btn btn-ghost" onClick={onAuth}>
            管理授權
          </button>
        </div>
      </div>

      {notice && (
        <div className={`alert ${notice.ok ? "alert-success" : "alert-error"}`}>{notice.text}</div>
      )}
      <div className="row" style={{ justifyContent: "flex-end" }}>
        <button className="btn btn-primary" type="submit" disabled={saving}>
          <Save size={15} />
          {saving ? "儲存中…" : "儲存設定"}
        </button>
      </div>
    </form>
  );
}
