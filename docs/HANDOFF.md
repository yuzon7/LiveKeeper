# 工作交接

- 使用中：無
- 更新：2026-12-31，Claude Code
- 分支：`claude/project-thread-fz15ry`

## 目前狀態

- 2.0.0（Tauri + Rust + React）改寫已提交在本機分支，尚未推送或發布；`72147fd` 是最後一個 1.0.3 的 Python 版提交。
- 1.0.3 的功能缺漏已補齊，舊版測試的主要流程已移植到 `src-tauri/tests/`。
- 2026-12-31 19:00 已重新建置：`dist/LiveKeeper-v2.0.0/` 與 `release/LiveKeeper-v2.0.0-win64.zip`。
- 驗證：`cargo test` 51 項全過、`npm run build` 與 `build_exe.ps1` 成功。
- 實測：19:00 這份 exe 可啟動、切換兩版介面，經典介面儲存設定後開機啟動項目不變。前一份（12/30 建置）可錄製直播、合併 MP4、顯示修復報告與儲存設定。

## 未驗證

- 實機未測：帳號授權、開台自動錄製、開機自動啟動、系統匣選單、Windows 10。
- `.github/workflows/tests.yml` 已改成 Node + Rust，尚未在 GitHub 上跑過。

## 下一步（都要先取得使用者同意）

1. 推送分支，並確認 GitHub 上的自動測試通過。
2. 發布前更新 `README.md` 與 `website/` 的版本及下載連結，目前仍指向 1.0.3。
3. 決定只發布免安裝版，或同時提供安裝程式（`tauri.conf.json` 目前設定的 NSIS 沒有內附 ffmpeg）。

## 注意

- 修改前的 Tauri 原始碼備份在 `legacy/tauri-before-20261230/`（不進 Git）。
- 測試會用到 PATH 中的 ffmpeg；`expired_live_stream…` 需要約 30 秒，屬正常。
