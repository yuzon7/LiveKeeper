$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

# LiveKeeper Windows x64 Portable Build Script
Set-Location $PSScriptRoot

$initContent = Get-Content "vodlib\__init__.py" -Raw -Encoding UTF8
if ($initContent -match '__version__\s*=\s*"([^"]+)"') {
    $version = $matches[1]
} else {
    throw "Could not determine __version__ from vodlib\__init__.py"
}

Write-Host "==> Version: v$version" -ForegroundColor Cyan

Write-Host "==> Checking PyInstaller..." -ForegroundColor Cyan
py -m PyInstaller --version
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller not found. Installing..." -ForegroundColor Yellow
    py -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$argsList = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onedir",
    "--windowed",
    "--uac-admin",
    "--name", "LiveKeeper",
    "--icon", "ico\TwitchVodRecorder.ico",
    "--add-data", "ico\TwitchVodRecorder.ico;ico",
    "--version-file", "version_info.txt",
    "main.py"
)

Write-Host "==> Building LiveKeeper.exe..." -ForegroundColor Cyan
py @argsList
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
if ($ffmpeg) {
    Write-Host "==> Bundling ffmpeg.exe from $($ffmpeg.Source)..." -ForegroundColor Cyan
    Copy-Item $ffmpeg.Source "dist\LiveKeeper\ffmpeg.exe" -Force
} else {
    Write-Host "[WARN] ffmpeg.exe not found in PATH. Copy ffmpeg.exe into dist\LiveKeeper\ before zipping!" -ForegroundColor Yellow
}

if (Test-Path "FFMPEG_LICENSE.txt") {
    Copy-Item "FFMPEG_LICENSE.txt" "dist\LiveKeeper\FFMPEG_LICENSE.txt" -Force
}

$readme = @"
LiveKeeper v$version (Windows x64 Portable)

使用說明：
1. 解壓縮整個資料夾到任意位置（建議不要放在 Program Files）。
2. 雙擊 LiveKeeper.exe 啟動（會要求系統管理員權限）。
3. 設定檔 settings.json 會建立在 LiveKeeper.exe 同一個資料夾。
4. 預設影片儲存位置：%USERPROFILE%\Videos\TwitchVOD，可在主畫面下方修改。
5. 遇到問題可點選程式右下方的「回報問題」，會自動前往官網並帶入版本號。
6. 若曾勾選「開機時在背景啟動」，升級至 v1.0.2 後請取消勾選再重新勾選一次，
   系統將改以工作排程器（最高權限）註冊開機自動啟動，避免被 Windows 阻擋。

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
Set-Content -Path "dist\LiveKeeper\README.txt" -Value $readme -Encoding UTF8

New-Item -ItemType Directory -Force "release" | Out-Null
$zipPath = "release\LiveKeeper-v$version-win64.zip"
if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
Compress-Archive -Path "dist\LiveKeeper" -DestinationPath $zipPath -CompressionLevel Optimal

$zipItem = Get-Item $zipPath
$sizeMB = "{0:N1}" -f ($zipItem.Length / 1MB)
$sha256 = (Get-FileHash $zipPath -Algorithm SHA256).Hash

Write-Host "==> Build complete: dist\LiveKeeper\LiveKeeper.exe" -ForegroundColor Green
Write-Host "==> Release ZIP:    $zipPath ($sizeMB MB)" -ForegroundColor Green
Write-Host "==> SHA-256:        $sha256" -ForegroundColor Green
