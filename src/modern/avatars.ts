import { useEffect, useState } from "react";
import { api } from "../api";
import type { Streamer } from "../types";

const AVATAR_KEY = "livekeeper.avatars";

type AvatarMap = Record<string, string>;

function loadAvatars(): AvatarMap {
  try {
    return JSON.parse(localStorage.getItem(AVATAR_KEY) ?? "{}") as AvatarMap;
  } catch {
    return {};
  }
}

/** 本次執行已查過的帳號，避免找不到頭像時反覆查詢。 */
const looked = new Set<string>();

/** 監看清單的頭像網址。每位實況主只查一次，結果存在本機。 */
export function useAvatars(streamers: Streamer[]): AvatarMap {
  const [avatars, setAvatars] = useState<AvatarMap>(loadAvatars);
  const logins = streamers.map((s) => s.login).join(",");

  useEffect(() => {
    let cancelled = false;
    const missing = logins.split(",").filter((l) => l && !loadAvatars()[l] && !looked.has(l));
    void (async () => {
      for (const login of missing) {
        if (cancelled) return;
        looked.add(login);
        const found = await api.searchChannels(login).catch(() => []);
        const url = found.find((c) => c.login.toLowerCase() === login.toLowerCase())?.avatar_url;
        if (!url) continue;
        const next = { ...loadAvatars(), [login]: url };
        localStorage.setItem(AVATAR_KEY, JSON.stringify(next));
        if (!cancelled) setAvatars(next);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [logins]);

  return avatars;
}
