@echo off
setlocal
title MeetNote Installer (Windows)

:: Release workflow stamps MEETNOTE_REF to the exact release tag (e.g. v0.2.0-beta.1)
if "%MEETNOTE_REF%"=="" set "MEETNOTE_REF=main"
if "%MEETNOTE_REPO%"=="" set "MEETNOTE_REPO=https://github.com/Aryaman-chandra/meetnote.git"

echo ============================================================
echo   MeetNote Installer for Windows 10 / 11
echo   Local Meeting Recorder, Timestamped Notes ^& Tray App
echo ============================================================
echo.
echo Installing version: %MEETNOTE_REF%
echo This takes about 1-2 minutes on first install. Please wait...
echo.

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop'; " ^
  "$Ref = $env:MEETNOTE_REF; $Repo = $env:MEETNOTE_REPO; " ^
  "if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { " ^
  "  Write-Host '==> Installing uv package runner...' -ForegroundColor Cyan; " ^
  "  irm https://astral.sh/uv/install.ps1 | iex; " ^
  "  $env:Path = \"$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:Path\"; " ^
  "} " ^
  "if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) { " ^
  "  if (Get-Command winget -ErrorAction SilentlyContinue) { " ^
  "    Write-Host '==> Installing ffmpeg (for audio playback mix)...' -ForegroundColor Cyan; " ^
  "    winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements; " ^
  "  } " ^
  "} " ^
  "Write-Host '==> Installing MeetNote (with local Whisper, WASAPI loopback, Tray & Hotkeys)...' -ForegroundColor Cyan; " ^
  "uv tool install --force \"meetnote[local-stt,diarize-light,windows,hotkey,tray] @ git+$Repo@$Ref\"; " ^
  "$env:Path = \"$env:USERPROFILE\.local\bin;$env:Path\"; " ^
  "$MeetNoteExe = (Get-Command meetnote -ErrorAction SilentlyContinue).Source; " ^
  "if (-not $MeetNoteExe) { $MeetNoteExe = \"$env:USERPROFILE\.local\bin\meetnote.exe\" }; " ^
  "& $MeetNoteExe config --init | Out-Null; " ^
  "$AppDir = \"$env:LOCALAPPDATA\MeetNote\"; New-Item -ItemType Directory -Force -Path $AppDir | Out-Null; " ^
  "$VbsPath = \"$AppDir\launch-meetnote.vbs\"; " ^
  "$VbsContent = \"Set WshShell = CreateObject(`\"WScript.Shell`\")\" + \"`r`n\" + \"WshShell.Run `\"\"\"\" + $MeetNoteExe + \"`\"\" tray`\", 0, False\"; " ^
  "Set-Content -Path $VbsPath -Value $VbsContent -Encoding ASCII; " ^
  "$Wsh = New-Object -ComObject WScript.Shell; " ^
  "$DesktopLnk = $Wsh.CreateShortcut(\"$env:USERPROFILE\Desktop\MeetNote.lnk\"); " ^
  "$DesktopLnk.TargetPath = 'wscript.exe'; $DesktopLnk.Arguments = \"`\"$VbsPath`\"\"; $DesktopLnk.Description = 'MeetNote Local Meeting Recorder'; $DesktopLnk.Save(); " ^
  "$StartDir = \"$env:APPDATA\Microsoft\Windows\Start Menu\Programs\"; " ^
  "$StartLnk = $Wsh.CreateShortcut(\"$StartDir\MeetNote.lnk\"); " ^
  "$StartLnk.TargetPath = 'wscript.exe'; $StartLnk.Arguments = \"`\"$VbsPath`\"\"; $StartLnk.Description = 'MeetNote Local Meeting Recorder'; $StartLnk.Save(); " ^
  "Write-Host ''; Write-Host '==> Running quick audio check:' -ForegroundColor Cyan; " ^
  "& $MeetNoteExe doctor; " ^
  "Write-Host ''; Write-Host 'MeetNote installed! Created Desktop and Start Menu shortcuts.' -ForegroundColor Green; " ^
  "Write-Host 'Launching MeetNote now (look for the MeetNote icon in your taskbar tray)...' -ForegroundColor Green; " ^
  "Start-Process 'wscript.exe' -ArgumentList \"`\"$VbsPath`\"\""

if errorlevel 1 (
    echo.
    echo [ERROR] Installation ran into a problem. Please screenshot this window and share it with us.
    pause
    exit /b 1
)

echo.
echo All done! You can close this window and use the "MeetNote" icon on your Desktop anytime.
pause
