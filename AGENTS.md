# LiveKeeper 專案規則（Claude Code 與 Antigravity 共用）

規則只寫在這一份。`CLAUDE.md` 只負責匯入本檔，不要另外建立 `GEMINI.md` 或把規則寫進其中一個工具的私有記憶。

## 交接

- 開工前：讀 `docs/HANDOFF.md`，再執行 `git status` 與 `git log -5 --oneline`。三者不一致時以 Git 和實際檔案為準，並告訴使用者。
- `docs/HANDOFF.md` 的「使用中」若是另一個工具，先問使用者，不要改檔案。
- 開始改檔案前，把「使用中」改成自己；收工、換工具或額度快用完前，更新整份交接並把「使用中」改回「無」。
- 交接只寫目前狀態，舊內容直接改寫，不累積歷史。沒驗證過的事要寫明「未驗證」。
- 不是自己造成的未提交變更都屬於使用者或另一個工具：不可還原、覆蓋、`git stash`、`git reset --hard` 或 `git clean`。

## 錄影安全

- 使用者可能正用已安裝的 LiveKeeper 錄影。未經使用者同意，不可結束 `LiveKeeper.exe` 或 `ffmpeg.exe`，也不可更動錄影與暫存資料夾。
- 新版啟動時會掃描暫存資料夾並自動接手續傳。舊版還在錄影時，不可啟動新版（包含 `npm run tauri dev`）。
- 使用者會在這台電腦玩遊戲：背景功能不可跳視窗、搶焦點或大量占用磁碟、CPU、網路。

## 程式碼看不出來的事

- 介面有新版 `src/modern/` 與經典版 `src/App.tsx`，由 `src/Root.tsx` 切換。使用者看得到的功能兩版都要有，現有功能不可減少。
- 直播結束後，被消音的 VOD 片段實測無法還原；保留原音要靠直播中錄製，不要投入事後還原。
- 版本號同時寫在 `package.json`、`src-tauri/Cargo.toml`、`src-tauri/tauri.conf.json`，三處必須一致。
- 不可執行 `dune-init` 或安裝它的鉤子，它會刪除原始碼註解；使用者明確要求時才可以。
- 不可提交 `settings.json`、授權金鑰或錄影檔。這個儲存庫是公開的，交接內容也不可寫入個人資料。
- 推送、發布 Release 前先取得使用者同意。

## 驗證

指令在 `README.md` 的「從原始碼執行 / 打包」與 `.github/workflows/tests.yml`。改前端至少跑 `npm run build`；改 Rust 要先建置前端再跑測試。
