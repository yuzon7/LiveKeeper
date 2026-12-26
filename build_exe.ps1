$ErrorActionPreference = "Stop"

# LiveKeeper Windows x64 Portable Build Script
Set-Location $PSScriptRoot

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

Write-Host "==> Build complete: dist\LiveKeeper\LiveKeeper.exe" -ForegroundColor Green
