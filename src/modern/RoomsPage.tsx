import { useEffect, useRef, useState } from "react";
import {
  Check,
  FolderOpen,
  GripVertical,
  Play,
  PlusCircle,
  Search,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { api, formatBytes, formatDuration } from "../api";
import type { AppStateSnapshot, JobView, SearchChannelResult, Streamer } from "../types";
import { useAvatars } from "./avatars";
import { activeJobsOf, isActiveJob, isRecordingJob } from "./useLiveKeeper";

interface Props {
  state: AppStateSnapshot;
  run: (action: () => Promise<unknown>) => Promise<void>;
  onStopJob: (job: JobView) => void;
}

function Avatar({ name, url, status }: { name: string; url?: string; status: string }) {
  const [failedUrl, setFailedUrl] = useState("");
  if (url && url !== failedUrl) {
    return (
      <img
        src={url}
        alt=""
        draggable={false}
        className={`avatar-circle avatar-img ${status}`}
        onError={() => setFailedUrl(url)}
      />
    );
  }
  return <div className={`avatar-circle ${status}`}>{(name.trim()[0] || "#").toUpperCase()}</div>;
}

function Switch({ label, checked, onChange }: { label: string; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="switch-wrap">
      <span>{label}</span>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        className="switch-btn"
        onClick={() => onChange(!checked)}
      >
        <span className="switch-knob" />
      </button>
    </label>
  );
}

export function RoomsPage({ state, run, onStopJob }: Props) {
  const { settings, jobs } = state;
  const [input, setInput] = useState("");
  const [results, setResults] = useState<SearchChannelResult[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState(-1);
  const [error, setError] = useState("");
  const [dragLogin, setDragLogin] = useState<string | null>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const seq = useRef(0);
  const avatars = useAvatars(settings.streamers);

  const keyword = input.trim();
  const added = new Set(settings.streamers.map((s) => s.login));
  const recording = jobs.filter(isRecordingJob).length;
  const active = jobs.filter(isActiveJob).length;

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, []);

  const search = async (query: string) => {
    const mine = ++seq.current;
    setSearching(true);
    setError("");
    try {
      const found = await api.searchChannels(query);
      if (mine !== seq.current) return;
      setResults(found);
      setPicked(-1);
      setOpen(true);
    } catch (e) {
      if (mine === seq.current) setError(`搜尋失敗：${String(e)}`);
    } finally {
      if (mine === seq.current) setSearching(false);
    }
  };

  useEffect(() => {
    // 貼上頻道網址時直接按新增即可，不需要搜尋
    if (!keyword || /twitch\.tv/i.test(keyword)) {
      seq.current++;
      setResults(null);
      setSearching(false);
      setOpen(false);
      setError("");
      return;
    }
    const timer = setTimeout(() => void search(keyword), 260);
    return () => clearTimeout(timer);
  }, [keyword]);

  const addStreamer = async (login: string, name = "") => {
    if (!login) return;
    setError("");
    try {
      await api.addStreamer(login, name);
      setInput("");
    } catch (e) {
      setError(String(e));
    }
  };

  const dropOn = (target: string) => {
    const logins = settings.streamers.map((s) => s.login);
    const from = dragLogin ? logins.indexOf(dragLogin) : -1;
    const to = logins.indexOf(target);
    setDragLogin(null);
    if (from < 0 || to < 0 || from === to) return;
    logins.splice(to, 0, ...logins.splice(from, 1));
    void run(() => api.reorderStreamers(logins));
  };

  const openFolder = (st: Streamer) => {
    // 資料夾還不存在時，後端會改開上一層的儲存位置
    const folder =
      activeJobsOf(st, jobs)[0]?.folder ||
      jobs.find((j) => [st.name, st.login].includes(j.folder))?.folder ||
      st.name ||
      st.login;
    const path = settings.by_channel ? `${settings.save_dir}\\${folder}` : settings.save_dir;
    void run(() => api.openInExplorer(path));
  };

  return (
    <>
      <section className="hero-row" aria-label="搜尋與狀態">
        <div className="panel-card quick-add-card">
          <div className="search-anchor-wrap" ref={wrapRef}>
            <form
              className="quick-add-form"
              onSubmit={(e) => {
                e.preventDefault();
                const choice = open ? results?.[picked] : undefined;
                void addStreamer(choice?.login ?? keyword, choice?.label);
              }}
            >
              <input
                className="input-pill"
                type="text"
                placeholder="搜尋實況主名稱，或輸入帳號、頻道網址"
                aria-label="搜尋實況主"
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing) return; // 中日韓輸入法選字中
                  if (e.key === "Escape") setOpen(false);
                  if (!open || !results?.length) return;
                  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
                    e.preventDefault();
                    const step = e.key === "ArrowDown" ? 1 : -1;
                    setPicked((i) => Math.min(results.length - 1, Math.max(-1, i + step)));
                  }
                }}
                onFocus={() => results !== null && setOpen(true)}
              />
              <button
                className="btn btn-ghost"
                type="button"
                disabled={searching || !keyword}
                onClick={() => void search(keyword)}
              >
                <Search size={15} />
                {searching ? "搜尋中…" : "搜尋"}
              </button>
              <button className="btn btn-primary" type="submit" disabled={!keyword}>
                <PlusCircle size={15} />
                新增
              </button>
            </form>

            {open && results !== null && (
              <div className="search-dropdown">
                <div className="search-dropdown-head">
                  <span>搜尋結果（{results.length} 位）</span>
                  <button type="button" className="btn btn-ghost btn-sm" onClick={() => setOpen(false)}>
                    <X size={13} />
                    收合
                  </button>
                </div>
                {results.length === 0 ? (
                  <div className="search-dropdown-empty">
                    找不到符合「{keyword}」的實況主，可以改輸入帳號後按「新增」。
                  </div>
                ) : (
                  results.map((ch, i) => (
                    <div
                      key={ch.login}
                      className={`search-dropdown-item ${i === picked ? "picked" : ""}`}
                    >
                      <div className="search-dropdown-row">
                        <div className="room-identity">
                          <Avatar
                            name={ch.label}
                            url={ch.avatar_url}
                            status={ch.is_live ? "status-recording" : "status-idle"}
                          />
                          <div style={{ minWidth: 0 }}>
                            <div className="room-title-row">
                              <span className="room-name">{ch.label}</span>
                              {ch.is_live && <span className="status-pill status-recording">● 直播中</span>}
                            </div>
                            <div className="room-id-text">@{ch.login}</div>
                          </div>
                        </div>
                        {added.has(ch.login) ? (
                          <span className="btn btn-added-inert">
                            <Check size={14} />
                            已在清單
                          </span>
                        ) : (
                          <button
                            type="button"
                            className="btn btn-primary"
                            onClick={() => void addStreamer(ch.login, ch.label)}
                          >
                            <PlusCircle size={14} />
                            加入監看
                          </button>
                        )}
                      </div>
                    </div>
                  ))
                )}
              </div>
            )}
          </div>
          {error && <div className="alert alert-error">{error}</div>}
        </div>

        <div className="metrics-grid">
          <div className="metric-tile">
            <span className="metric-label">監看清單</span>
            <span className="metric-value">{settings.streamers.length} 位</span>
          </div>
          <div className="metric-tile">
            <span className="metric-label">錄製中</span>
            <span className={`metric-value ${recording > 0 ? "danger" : ""}`}>{recording} 路</span>
          </div>
          <div className="metric-tile">
            <span className="metric-label">其他任務</span>
            <span className="metric-value">{active - recording} 個</span>
          </div>
          <div className="metric-tile">
            <span className="metric-label">目前限速</span>
            <span className={`metric-value ${state.current_limit_mb > 0 ? "warn" : ""}`}>
              {state.current_limit_mb > 0 ? `${state.current_limit_mb} MB/s` : "無"}
            </span>
          </div>
        </div>
      </section>

      {state.watch_error && <div className="alert alert-error">{state.watch_error}</div>}

      {settings.streamers.length === 0 ? (
        <div className="panel-card empty-state">尚未新增實況主。在上方搜尋名稱或輸入帳號即可加入。</div>
      ) : (
        <section className="room-grid" aria-label="監看清單">
          {settings.streamers.map((st) => {
            const name = st.name || st.login;
            const status = state.status[st.login] || "等待查詢…";
            const online = status.startsWith("●");
            const mine = activeJobsOf(st, jobs);
            const live = mine.find(isRecordingJob);
            const stoppable = mine.find((j) => j.live && j.state !== "packaging");
            const other = mine.find((j) => j !== live);
            const tone = live ? "status-recording" : online ? "status-checking" : "status-idle";
            return (
              <article
                key={st.login}
                className={`room-card ${dragLogin === st.login ? "dragging" : ""}`}
                draggable
                onDragStart={() => setDragLogin(st.login)}
                onDragEnd={() => setDragLogin(null)}
                onDragOver={(e) => e.preventDefault()}
                onDrop={() => dropOn(st.login)}
              >
                <div className="room-head">
                  <div className="room-identity">
                    <span className="drag-handle" title="拖曳調整順序">
                      <GripVertical size={16} />
                    </span>
                    <Avatar name={name} url={avatars[st.login]} status={tone} />
                    <div style={{ minWidth: 0 }}>
                      <div className="room-title-row">
                        <span className="room-name">{name}</span>
                        {live && <span className="status-pill status-recording">錄製中</span>}
                      </div>
                      <div className="room-id-text">@{st.login}</div>
                    </div>
                  </div>
                  <div className="switch-stack">
                    <Switch
                      label="開台自動錄"
                      checked={st.record}
                      onChange={(v) => void run(() => api.updateStreamer(st.login, v, st.vod))}
                    />
                    <Switch
                      label="自動抓 VOD"
                      checked={st.vod}
                      onChange={(v) => void run(() => api.updateStreamer(st.login, st.record, v))}
                    />
                  </div>
                </div>

                <div className={`room-progress-bar ${live ? "is-recording" : ""}`}>
                  <span>{status}</span>
                  <span className="mono-strong">
                    {live
                      ? `${formatDuration(live.stats.seconds)} · ${formatBytes(live.stats.bytes)}`
                      : other
                        ? "任務進行中"
                        : "待機中"}
                  </span>
                </div>

                <div className="room-actions">
                  {stoppable ? (
                    <button
                      type="button"
                      className="btn btn-danger btn-grow"
                      onClick={() => onStopJob(stoppable)}
                    >
                      <Square size={15} />
                      停止錄製
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="btn btn-soft btn-grow"
                      disabled={!online || mine.length > 0}
                      title={online ? "" : "目前沒有開台"}
                      onClick={() => void run(() => api.addUrls([`https://www.twitch.tv/${st.login}`]))}
                    >
                      <Play size={15} />
                      立即錄製
                    </button>
                  )}
                  <button type="button" className="btn btn-ghost" onClick={() => openFolder(st)}>
                    <FolderOpen size={15} />
                    開啟資料夾
                  </button>
                  <button
                    type="button"
                    className="btn btn-icon-danger"
                    onClick={() => void run(() => api.removeStreamer(st.login))}
                  >
                    <Trash2 size={15} />
                    移除
                  </button>
                </div>
              </article>
            );
          })}
        </section>
      )}
    </>
  );
}
