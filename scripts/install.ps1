# MeetNote one-line installer for Windows 10 / 11 (PowerShell)
# Usage:
#   irm https://raw.githubusercontent.com/Aryaman-chandra/meetnote/main/scripts/install.ps1 | iex
# Or pin a release tag:
#   $env:MEETNOTE_REF="v0.2.0-beta.1"; irm https://raw.githubusercontent.com/Aryaman-chandra/meetnote/main/scripts/install.ps1 | iex

$ErrorActionPreference = "Stop"
$Repo = if ($env:MEETNOTE_REPO) { $env:MEETNOTE_REPO } else { "https://github.com/Aryaman-chandra/meetnote.git" }
$Ref = if ($env:MEETNOTE_REF) { $env:MEETNOTE_REF } else { "main" }

Write-Host "==> Installing MeetNote ($Ref) on Windows..." -ForegroundColor Cyan

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "==> Installing uv..." -ForegroundColor Yellow
    irm https://astral.sh/uv/install.ps1 | iex
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
}

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Host "==> Note: ffmpeg not found. Installing via winget (optional for mixed.opus playback & import)..." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
    } else {
        Write-Host "    Please install ffmpeg manually: winget install Gyan.FFmpeg" -ForegroundColor DarkYellow
    }
}

Write-Host "==> Installing meetnote[local-stt,diarize-light,windows,hotkey] via uv tool..." -ForegroundColor Cyan
uv tool install --force "meetnote[local-stt,diarize-light,windows,hotkey] @ git+${Repo}@${Ref}"

Write-Host "==> Initializing config & running diagnostics..." -ForegroundColor Cyan
meetnote config --init | Out-Null
meetnote doctor

Write-Host ""
Write-Host "MeetNote installed! Quick commands:" -ForegroundColor Green
Write-Host "  meetnote ui       # Open the local Web GUI (http://127.0.0.1:8765)"
Write-Host "  meetnote hotkey   # Global shortcuts (Alt+Shift+R toggle, Alt+Shift+P pause, Alt+Shift+B mark)"
Write-Host "  meetnote toggle   # Start / stop recording directly"
