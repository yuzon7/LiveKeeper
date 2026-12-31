import React, { useEffect, useState } from "react";
import { KeyRound, CheckCircle2, AlertCircle, X, Trash2 } from "lucide-react";
import { api, extractAuthToken } from "../api";

interface Props {
  hasAuthToken: boolean;
  onClose: () => void;
}

export const AuthModal: React.FC<Props> = ({ hasAuthToken, onClose }) => {
  const [token, setToken] = useState("");
  const [currentUser, setCurrentUser] = useState<[string, string] | null>(null);
  const [checking, setChecking] = useState(false);
  const [status, setStatus] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    if (hasAuthToken) {
      setChecking(true);
      api
        .checkCurrentAuth()
        .then((u) => {
          setCurrentUser(u);
          if (!u) {
            setStatus({
              ok: false,
              text: "目前已儲存的 auth-token 無效或已過期，建議更新或清除。",
            });
          }
        })
        .catch((e) => setStatus({ ok: false, text: `目前無法確認授權狀態：${String(e)}` }))
        .finally(() => setChecking(false));
    }
  }, [hasAuthToken]);

  const handleSave = async () => {
    const clean = extractAuthToken(token);
    if (!clean) {
      setStatus({ ok: false, text: "請先貼上 auth-token" });
      return;
    }
    setChecking(true);
    setStatus(null);
    try {
      const user = await api.verifyAuthToken(clean);
      if (!user) {
        setStatus({ ok: false, text: "驗證失敗：無效的 auth-token，請重新複製" });
        return;
      }
      await api.saveAuthToken(clean);
      setCurrentUser(user);
      setToken("");
      setStatus({
        ok: true,
        text: `驗證成功！已以 Windows DPAPI 安全加密儲存 (${user[1]} / @${user[0]})`,
      });
    } catch (e) {
      setStatus({ ok: false, text: `未儲存：${String(e)}` });
    } finally {
      setChecking(false);
    }
  };

  const handleClear = async () => {
    try {
      await api.saveAuthToken("");
      setCurrentUser(null);
      setToken("");
      setStatus({ ok: true, text: "已清除儲存的帳號授權" });
    } catch (e) {
      setStatus({ ok: false, text: `清除失敗：${String(e)}` });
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
            <KeyRound size={16} />
            <span>Twitch 帳號授權（選填，僅用於訂閱者限定 VOD）</span>
          </div>
          <button
            onClick={onClose}
            className="rounded p-1 hover:opacity-80"
            style={{ color: "var(--text-hint)" }}
          >
            <X size={16} />
          </button>
        </div>

        <div className="space-y-3 p-4 text-xs leading-relaxed">
          {hasAuthToken && (
            <div
              className="flex items-center justify-between rounded border px-3 py-2"
              style={{
                backgroundColor: "var(--bg-field)",
                borderColor: "var(--border-main)",
              }}
            >
              <div>
                {checking
                  ? "正在驗證目前授權狀態…"
                  : currentUser
                    ? `目前已授權：${currentUser[1]} (@${currentUser[0]})`
                    : "已設定 auth-token（尚未通過驗證）"}
              </div>
              <button
                onClick={handleClear}
                className="flex items-center gap-1 rounded border px-2 py-1 text-xs hover:opacity-90"
                style={{
                  borderColor: "var(--border-main)",
                  backgroundColor: "var(--bg-button)",
                  color: "var(--bad)",
                }}
              >
                <Trash2 size={12} />
                清除授權
              </button>
            </div>
          )}

          <div
            className="rounded border p-3 space-y-1.5"
            style={{
              backgroundColor: "var(--bg-field)",
              borderColor: "var(--border-main)",
              color: "var(--text-hint)",
            }}
          >
            <div className="font-semibold" style={{ color: "var(--text-main)" }}>
              如何安全取得 auth-token（只讀取 Cookie，無需在 Console 執行任何指令）：
            </div>
            <ol className="list-decimal space-y-1 pl-4">
              <li>在 Chrome / Edge 登入 <strong>www.twitch.tv</strong>，按 <strong>F12</strong> 開啟開發者工具。</li>
              <li>切換到 <strong>Application（應用程式）</strong> 分頁 → 左側展開 <strong>Cookies</strong> → 點選 <code>https://www.twitch.tv</code>。</li>
              <li>在右側表格找到名稱為 <strong><code>auth-token</code></strong> 的項目，複製其 <strong>Value（值）</strong> 貼到下方。</li>
            </ol>
            <div className="pt-1 text-[11px]">
              Token 會使用 Windows DPAPI 綁定本機使用者加密儲存，僅用於向 Twitch 官方 GQL 請求播放授權。
            </div>
          </div>

          <div className="space-y-1">
            <label className="block font-medium">貼上新的 auth-token：</label>
            <input
              type="password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              placeholder="貼上 auth-token（整串 Cookie 或含 OAuth 前綴也可以）"
              className="w-full rounded border px-3 py-1.5 text-xs outline-none"
              style={{
                backgroundColor: "var(--bg-field)",
                borderColor: "var(--border-main)",
                color: "var(--text-main)",
              }}
            />
          </div>

          {status && (
            <div
              className="flex items-start gap-2 rounded border px-3 py-2"
              style={{
                borderColor: status.ok ? "var(--good)" : "var(--bad)",
                color: status.ok ? "var(--good)" : "var(--bad)",
                backgroundColor: "var(--bg-field)",
              }}
            >
              {status.ok ? <CheckCircle2 size={14} className="mt-0.5 shrink-0" /> : <AlertCircle size={14} className="mt-0.5 shrink-0" />}
              <span>{status.text}</span>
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
            關閉
          </button>
          <button
            onClick={handleSave}
            disabled={checking}
            className="rounded px-4 py-1.5 text-xs font-medium disabled:opacity-50"
            style={{
              backgroundColor: "var(--accent)",
              color: "var(--accent-text)",
            }}
          >
            {checking ? "驗證中…" : "驗證並儲存"}
          </button>
        </div>
      </div>
    </div>
  );
};
