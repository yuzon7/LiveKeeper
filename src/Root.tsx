import { useLayoutEffect, useState } from "react";
import App from "./App";
import ModernApp from "./modern/ModernApp";
import { loadUiStyle, saveUiStyle, type UiStyle } from "./uiStyle";

/** 依使用者的選擇顯示新版或經典介面，兩者共用同一個後端狀態。 */
export default function Root() {
  const [style, setStyle] = useState<UiStyle>(loadUiStyle);

  // 必須早於子元件的主題 effect，避免切換時閃過另一版的配色
  useLayoutEffect(() => {
    document.documentElement.setAttribute("data-ui", style);
  }, [style]);

  const switchTo = (next: UiStyle) => {
    saveUiStyle(next);
    setStyle(next);
  };

  return style === "modern" ? (
    <ModernApp onUseClassic={() => switchTo("classic")} />
  ) : (
    <App onUseModern={() => switchTo("modern")} />
  );
}
