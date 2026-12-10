# MeetNote Installer for Windows 10 / 11 (PowerShell — zero git required!)
# Usage:
#   irm https://raw.githubusercontent.com/Aryaman-chandra/meetnote/main/scripts/install.ps1 | iex
# Or pin a release tag:
#   $env:MEETNOTE_REF="v0.2.0-beta.2"; irm https://raw.githubusercontent.com/Aryaman-chandra/meetnote/v0.2.0-beta.2/scripts/install.ps1 | iex

$ErrorActionPreference = "Stop"

$RepoSlug = if ($env:MEETNOTE_REPO_SLUG) { $env:MEETNOTE_REPO_SLUG } else { "Aryaman-chandra/meetnote" }
$Ref = if ($env:MEETNOTE_REF) { $env:MEETNOTE_REF } else { "main" }
$WheelUrl = if ($env:MEETNOTE_WHEEL_URL) { $env:MEETNOTE_WHEEL_URL } else { "" }

function Refresh-SessionPath {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $extra = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin"
    $env:Path = "$extra;$userPath;$machinePath"
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  MeetNote Installer for Windows 10 / 11" -ForegroundColor Cyan
Write-Host "  Local Meeting Recorder, Timestamped Notes & Tray App" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "Installing version: $Ref"

Refresh-SessionPath

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "==> Installing uv..." -ForegroundColor Yellow
    irm https://astral.sh/uv/install.ps1 | iex
    Refresh-SessionPath
}

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Host "==> Installing ffmpeg (for mixed audio playback & import)..." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
        Refresh-SessionPath
    } else {
        Write-Host "    Tip: Install ffmpeg manually via 'winget install Gyan.FFmpeg'." -ForegroundColor DarkYellow
    }
}

# Build HTTP wheel or archive zip URL so fresh Windows PCs NEVER need git installed
if ($WheelUrl) {
    $PkgUrl = $WheelUrl
} elseif ($Ref -match '^v\d') {
    $PkgUrl = "https://github.com/$RepoSlug/archive/refs/tags/$Ref.zip"
} else {
    $PkgUrl = "https://github.com/$RepoSlug/archive/refs/heads/$Ref.zip"
}

$Extras = "local-stt,diarize-light,windows,hotkey,tray"
Write-Host "==> Installing meetnote[$Extras] from $PkgUrl..." -ForegroundColor Cyan
uv tool install --force "meetnote[$Extras] @ $PkgUrl"
Refresh-SessionPath

$MeetNoteExe = (Get-Command meetnote -ErrorAction SilentlyContinue).Source
if (-not $MeetNoteExe) {
    $MeetNoteExe = "$env:USERPROFILE\.local\bin\meetnote.exe"
}

Write-Host "==> Initializing config..." -ForegroundColor Cyan
& $MeetNoteExe config --init | Out-Null

# Create silent VBS launcher (zero black console window) + Desktop & Start Menu shortcuts
$AppDir = "$env:LOCALAPPDATA\MeetNote"
New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
$VbsPath = "$AppDir\launch-meetnote.vbs"
$VbsLines = @(
    'Set WshShell = CreateObject("WScript.Shell")',
    ("WshShell.Run """""" + $MeetNoteExe + """ tray"", 0, False")
)
Set-Content -Path $VbsPath -Value $VbsLines -Encoding ASCII

try {
    $Wsh = New-Object -ComObject WScript.Shell
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    if ($DesktopDir) {
        $DesktopLnk = $Wsh.CreateShortcut((Join-Path $DesktopDir "MeetNote.lnk"))
        $DesktopLnk.TargetPath = "wscript.exe"
        $DesktopLnk.Arguments = "`"$VbsPath`""
        $DesktopLnk.Description = "MeetNote Local Meeting Recorder"
        $DesktopLnk.Save()
    }
    $StartDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
    if (Test-Path $StartDir) {
        $StartLnk = $Wsh.CreateShortcut((Join-Path $StartDir "MeetNote.lnk"))
        $StartLnk.TargetPath = "wscript.exe"
        $StartLnk.Arguments = "`"$VbsPath`""
        $StartLnk.Description = "MeetNote Local Meeting Recorder"
        $StartLnk.Save()
    }
    Write-Host "==> Created Desktop and Start Menu shortcuts for MeetNote." -ForegroundColor Green
} catch {
    Write-Host "    Note: Could not create shortcuts automatically: $_" -ForegroundColor DarkYellow
}

Write-Host ""
Write-Host "==> Running audio & environment diagnostics:" -ForegroundColor Cyan
& $MeetNoteExe doctor

Write-Host ""
Write-Host "MeetNote installed! Shortcuts:" -ForegroundColor Green
Write-Host "  Desktop / Start Menu: double-click 'MeetNote' (tray icon may be under taskbar '^' overflow)"
Write-Host "  Global Hotkeys (Windows): Ctrl+Alt+R (record), Ctrl+Alt+P (pause), Ctrl+Alt+B (bookmark), Ctrl+Alt+M (UI)"
Write-Host "  Debug logs: $AppDir\logs\"

if ($env:MEETNOTE_LAUNCH -eq "1") {
    Write-Host ""
    Write-Host "==> Launching MeetNote tray app & Web UI now..." -ForegroundColor Green
    Start-Process "wscript.exe" -ArgumentList "`"$VbsPath`""
}
