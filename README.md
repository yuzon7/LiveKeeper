# LiveKeeper

**為原音與穩定而生的 Twitch 自動錄製與下載工具（Windows x64 免安裝便攜版）**

官網：[https://yuzon7.github.io/LiveKeeper/](https://yuzon7.github.io/LiveKeeper/) · [問題回報](https://github.com/yuzon7/LiveKeeper/issues/new) · [下載最新版本](https://github.com/yuzon7/LiveKeeper/releases/latest)

---

## 核心特色

- **開台自動錄製（15 秒批次偵測）**：勾選頻道後背景低調常駐，開台直接自動錄製，不跳確認框。
- **重開機自動斷點續傳**：即時將任務來源、分類與資訊寫入暫存資料夾；意外關機或停電後重新開啟程式，會自動取回最新授權、保留已下載分片並補齊缺漏片段。
- **支援無 VOD 即時串流**：即使實況主關閉 VOD 自動存檔，也能自動切換成即時 HLS 串流從當下錄到關台。
- **雙重原音修復策略**：自動比對兩種標頭與候選網址，盡力還原被標記消音的片段。
- **全語系即時搜尋推測**：支援中文、日文、韓文、英文顯示名稱與帳號搜尋，即時顯示頭像與直播狀態。
- **遊戲模式自動降載與限速**：偵測全螢幕遊戲時自動降低 CPU / 磁碟 I/O 優先權、套用限速上限，並暫緩封裝直到遊戲結束。
- **自訂儲存與暫存位置**：可自由指定成品資料夾與 SSD 暫存資料夾，或交由程式自動挑選。
- **免登入、無廣告、無遙測**：所有公開功能皆免登入 Twitch 帳號，設定檔完全保存在本機。

## 快速開始

1. 前往 [Releases](https://github.com/yuzon7/LiveKeeper/releases/latest) 下載 **`LiveKeeper-v1.0.1-win64.zip`**。
2. 解壓縮到任意資料夾（建議不要放在 `Program Files`）。
3. 雙擊 **`LiveKeeper.exe`** 啟動（會要求系統管理員權限）。
   - 若首次啟動出現 Microsoft Defender SmartScreen「不明的發行者」提醒，這是尚未購買程式碼簽章憑證所致；比對 Release 頁面的 `SHA-256`（或檢視 [VirusTotal 掃描報告](https://www.virustotal.com/gui/file/af02ea53e3c89e07afbaf924e53c43a64bd416fe795cfd887bf71dddc6de1806)）後點選 **「其他資訊 → 仍要執行」** 即可。
4. 在上方搜尋並加入實況主，勾選「開台自動錄製」即可開始背景監看。
   - 升級自 v1.0.0 且原本有勾選「開機時在背景啟動」的使用者，請取消勾選再重新勾選一次，讓程式改以工作排程器（最高權限）註冊開機啟動。

## 系統需求

- Windows 10 / 11（64-bit）
- 已內附 `ffmpeg.exe`，無須額外安裝其他依賴。

## 從原始碼執行 / 打包

```powershell
# 直接執行（需 Python 3.10+ 與 ffmpeg）
py main.py

# 執行單元測試
py -m unittest discover -s tests -v

# 打包成 Windows x64 EXE
powershell -ExecutionPolicy Bypass -File build_exe.ps1
```

## 問題回報與建議

在軟體主畫面下方點選 **「回報問題」**，或直接前往 [GitHub Issues](https://github.com/yuzon7/LiveKeeper/issues/new) 填寫版本號與錯誤說明（可附上 `error.log`）。

## 贊助支持

LiveKeeper 完全免費。如果這個工具對你有幫助，歡迎透過 USDT 贊助支持開發維護：

- **網路**：`BEP-20 (BNB Smart Chain)`（請勿使用 ERC-20 / TRC-20）
- **地址**：`0x5ef8a29676e977e80b035e4faccb16804a79fde0`

## 免責聲明

- 本工具僅供個人合法備份與觀看使用，請遵守 Twitch 服務條款與相關著作權規範。
- 發布包內附 [FFmpeg](https://ffmpeg.org/)，依其原始授權條款散布。
