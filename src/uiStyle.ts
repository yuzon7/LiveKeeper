/** 介面樣式：modern 為浪 Live VOD 樣式，classic 為原本的介面。 */
export type UiStyle = "modern" | "classic";

const STYLE_KEY = "livekeeper.ui-style";

export function loadUiStyle(): UiStyle {
  return localStorage.getItem(STYLE_KEY) === "classic" ? "classic" : "modern";
}

export function saveUiStyle(style: UiStyle) {
  localStorage.setItem(STYLE_KEY, style);
}
