$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

# LiveKeeper Windows x64 Portable Build Script
Set-Location $PSScriptRoot

$defaultPython = "C:\Users\yuzon7\AppData\Local\Python\pythoncore-3.15-64\python.exe"
if ($env:PYTHON_EXE) {
    if (Test-Path $env:PYTHON_EXE) {
        $pythonExe = $env:PYTHON_EXE
    } else {
        $resolvedPy = Get-Command $env:PYTHON_EXE -ErrorAction SilentlyContinue
        if (-not $resolvedPy) {
            throw "PYTHON_EXE '$($env:PYTHON_EXE)' was not found."
        }
        $pythonExe = $resolvedPy.Source
    }
} elseif (Test-Path $defaultPython) {
    $pythonExe = $defaultPython
} else {
    $pythonExe = "py"
}

$initContent = Get-Content "vodlib\__init__.py" -Raw -Encoding UTF8
if ($initContent -match '__version__\s*=\s*"([^"]+)"') {
    $version = $matches[1]
} else {
    throw "Could not determine __version__ from vodlib\__init__.py"
}

Write-Host "==> Version: v$version" -ForegroundColor Cyan
Write-Host "==> Python:  $pythonExe" -ForegroundColor Cyan

Write-Host "==> Checking PyInstaller..." -ForegroundColor Cyan
$prevEAP = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $pythonExe -m PyInstaller --version
$pyiExit = $LASTEXITCODE
$ErrorActionPreference = $prevEAP
if ($pyiExit -ne 0) {
    Write-Host "PyInstaller not found. Installing..." -ForegroundColor Yellow
    $ErrorActionPreference = "Continue"
    & $pythonExe -m pip install pyinstaller
    $pipExit = $LASTEXITCODE
    $ErrorActionPreference = $prevEAP
    if ($pipExit -ne 0) { exit $pipExit }
}

$argsList = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onedir",
    "--windowed",
    "--name", "LiveKeeper",
    "--icon", "ico\TwitchVodRecorder.ico",
    "--add-data", "ico\TwitchVodRecorder.ico;ico",
    "--version-file", "version_info.txt",
    "main.py"
)

Write-Host "==> Building LiveKeeper.exe..." -ForegroundColor Cyan
$ErrorActionPreference = "Continue"
& $pythonExe @argsList
$buildExit = $LASTEXITCODE
$ErrorActionPreference = $prevEAP
if ($buildExit -ne 0) { exit $buildExit }

$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
if (-not $ffmpeg -or -not (Test-Path $ffmpeg.Source)) {
    throw "ffmpeg.exe not found in PATH. Install FFmpeg or add it to PATH before building."
}
$bundledFfmpeg = "dist\LiveKeeper\ffmpeg.exe"
Write-Host "==> Bundling ffmpeg.exe from $($ffmpeg.Source)..." -ForegroundColor Cyan
Copy-Item $ffmpeg.Source $bundledFfmpeg -Force

$ErrorActionPreference = "Continue"
$ffmpegVersionLine = (& $bundledFfmpeg -version | Select-Object -First 1)
$ffmpegExit = $LASTEXITCODE
$ErrorActionPreference = $prevEAP
if ($ffmpegExit -ne 0 -or -not $ffmpegVersionLine) {
    throw "Failed to inspect bundled ffmpeg.exe version (exit code $ffmpegExit)."
}
$ffmpegSha256 = (Get-FileHash $bundledFfmpeg -Algorithm SHA256).Hash
Write-Host "==> FFmpeg version: $ffmpegVersionLine" -ForegroundColor Cyan
Write-Host "==> FFmpeg SHA-256: $ffmpegSha256" -ForegroundColor Cyan

if (!(Test-Path "FFMPEG_LICENSE.txt")) {
    throw "FFMPEG_LICENSE.txt not found. Bundling FFmpeg requires shipping its license text."
}
Copy-Item "FFMPEG_LICENSE.txt" "dist\LiveKeeper\FFMPEG_LICENSE.txt" -Force

$readme = @"
LiveKeeper v$version (Windows x64 Portable)

使用說明：
1. 解壓縮整個資料夾到任意位置。
2. 雙擊 LiveKeeper.exe 啟動（不需系統管理員權限）。
3. 設定檔 settings.json 與滾動式日誌會儲存在 %APPDATA%\LiveKeeper\，更新覆蓋程式資料夾不會遺失設定；
   首次啟動若程式資料夾旁已有舊版 settings.json，會自動複製遷移過去。
4. 預設影片儲存位置：%USERPROFILE%\Videos\TwitchVOD，可在主畫面下方修改。
5. 遇到問題可點選程式右下方的「回報問題」，會自動前往官網並帶入版本號。
6. 若曾勾選「開機時在背景啟動」，升級後請取消勾選再重新勾選一次，
   系統將改以一般權限的 Windows 啟動登錄機碼自動在背景啟動。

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
