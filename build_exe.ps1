$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

# LiveKeeper Windows x64 Portable Build Script (Tauri)
Set-Location $PSScriptRoot

function Invoke-Native([scriptblock]$Command, [string]$Name) {
    # 原生程式會把一般訊息寫到 stderr，只能以結束代碼判斷成敗
    $ErrorActionPreference = "Continue"
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "$Name failed (exit code $LASTEXITCODE)." }
}

$version = (Get-Content "src-tauri\tauri.conf.json" -Raw -Encoding UTF8 | ConvertFrom-Json).version
$packageVersion = (Get-Content "package.json" -Raw -Encoding UTF8 | ConvertFrom-Json).version
$cargoVersion = [regex]::Match((Get-Content "src-tauri\Cargo.toml" -Raw -Encoding UTF8), '(?m)^version = "([^"]+)"').Groups[1].Value
if ($version -ne $packageVersion -or $version -ne $cargoVersion) {
    throw "Version mismatch: tauri.conf.json=$version package.json=$packageVersion Cargo.toml=$cargoVersion"
}
Write-Host "==> Version: v$version" -ForegroundColor Cyan

# 每個版本使用獨立資料夾，不影響其他版本的成品
$packageDir = "dist\LiveKeeper-v$version\LiveKeeper"
function Assert-NotRunning {
    # 使用者可能正用這份成品錄影，不可覆寫
    $target = Join-Path $PSScriptRoot "$packageDir\LiveKeeper.exe"
    if (Get-Process LiveKeeper -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $target }) {
        throw "$target is running. Close it before packaging."
    }
}
Assert-NotRunning

$ffmpeg = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
if (-not $ffmpeg) { throw "ffmpeg.exe not found in PATH. Install FFmpeg or add it to PATH before building." }
if (-not (Test-Path "FFMPEG_LICENSE.txt")) {
    throw "FFMPEG_LICENSE.txt not found. Bundling FFmpeg requires shipping its license text."
}

if (-not (Test-Path "node_modules")) { Invoke-Native { npm.cmd ci } "npm ci" }
Write-Host "==> Building LiveKeeper.exe..." -ForegroundColor Cyan
Invoke-Native { npm.cmd run tauri -- build --no-bundle } "tauri build"

Assert-NotRunning
New-Item -ItemType Directory -Force $packageDir | Out-Null
Copy-Item "src-tauri\target\release\LiveKeeper.exe" $packageDir -Force
Copy-Item "FFMPEG_LICENSE.txt" $packageDir -Force
$bundledFfmpeg = "$packageDir\ffmpeg.exe"
Write-Host "==> Bundling ffmpeg.exe from $($ffmpeg.Source)..." -ForegroundColor Cyan
Copy-Item $ffmpeg.Source $bundledFfmpeg -Force
$ffmpegVersion = Invoke-Native { & $bundledFfmpeg -version } "ffmpeg -version" | Select-Object -First 1
Write-Host "==> FFmpeg version: $ffmpegVersion" -ForegroundColor Cyan
Write-Host "==> FFmpeg SHA-256: $((Get-FileHash $bundledFfmpeg -Algorithm SHA256).Hash)" -ForegroundColor Cyan

$readme = @"
LiveKeeper v$version (Windows x64 Portable)

使用說明：
1. 解壓縮整個資料夾到任意位置。
2. 雙擊 LiveKeeper.exe 啟動（不需系統管理員權限）。
3. 設定檔 settings.json 與滾動式日誌會儲存在 %APPDATA%\LiveKeeper\，更新覆蓋程式資料夾不會遺失設定；
   首次啟動若程式資料夾旁已有舊版 settings.json，會自動複製遷移過去。
4. 預設影片儲存位置：%USERPROFILE%\Videos\TwitchVOD，可在主畫面下方修改。
5. 遇到問題可點選主畫面下方的「回報問題」，會自動前往官網並帶入版本號。
6. 若曾勾選「開機時在背景啟動」，升級後請取消勾選再重新勾選一次，
   系統將改以一般權限的 Windows 啟動登錄機碼自動在背景啟動。

Windows 10 若無法開啟視窗，請先安裝 Microsoft Edge WebView2 Runtime（Windows 11 已內建）：
https://developer.microsoft.com/microsoft-edge/webview2/

關於 Microsoft Defender SmartScreen 提示：
- 本軟體為免費開源工具，尚未購買昂貴的程式碼簽章憑證，因此首次啟動時
  Windows 可能會顯示「已保護您的電腦 / 不明的發行者」。
- 您可以先透過官方發布頁提供的 SHA-256 驗證碼確認檔案未被竄改，
  確認無誤後點選「其他資訊」->「仍要執行」即可啟動。

第三方元件與授權：
- 本軟體內附 FFmpeg (https://ffmpeg.org/)。
- FFmpeg 依其原始授權條款 (LGPL 2.1+ / GPL 2.0+) 散布，詳見官方網站：
  https://ffmpeg.org/legal.html
- 本工具僅供個人合法備份與觀看使用。
"@
Set-Content -Path "$packageDir\README.txt" -Value $readme -Encoding UTF8

New-Item -ItemType Directory -Force "release" | Out-Null
$zipPath = "release\LiveKeeper-v$version-win64.zip"
# 剛複製或執行過的 exe 可能正被防毒軟體掃描而暫時鎖住，稍等後重試
for ($attempt = 1; ; $attempt++) {
    try {
        Compress-Archive -Path $packageDir -DestinationPath $zipPath -CompressionLevel Optimal -Force -ErrorAction Stop
        break
    } catch {
        if ($attempt -ge 10) { throw }
        Start-Sleep -Seconds 3
    }
}

$sizeMB = "{0:N1}" -f ((Get-Item $zipPath).Length / 1MB)
Write-Host "==> Build complete: $packageDir\LiveKeeper.exe" -ForegroundColor Green
Write-Host "==> Release ZIP:    $zipPath ($sizeMB MB)" -ForegroundColor Green
Write-Host "==> SHA-256:        $((Get-FileHash $zipPath -Algorithm SHA256).Hash)" -ForegroundColor Green
