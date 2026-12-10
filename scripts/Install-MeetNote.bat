@echo off
setlocal
title MeetNote Installer (Windows)

:: Release workflow stamps MEETNOTE_REF and MEETNOTE_WHEEL_URL for each release tag
if "%MEETNOTE_REF%"=="" set "MEETNOTE_REF=main"
if "%MEETNOTE_REPO_SLUG%"=="" set "MEETNOTE_REPO_SLUG=Aryaman-chandra/meetnote"
if "%MEETNOTE_WHEEL_URL%"=="" set "MEETNOTE_WHEEL_URL="
set "MEETNOTE_LAUNCH=1"

set "LOCAL_PS1=%~dp0install.ps1"
set "TEMP_PS1=%TEMP%\meetnote-install.ps1"

if exist "%LOCAL_PS1%" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%LOCAL_PS1%"
) else (
    echo Downloading MeetNote installer (%MEETNOTE_REF%)...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/%MEETNOTE_REPO_SLUG%/%MEETNOTE_REF%/scripts/install.ps1' -OutFile '%TEMP_PS1%'"
    if errorlevel 1 (
        echo [ERROR] Could not download install.ps1. Check your internet connection.
        pause
        exit /b 1
    )
    powershell -NoProfile -ExecutionPolicy Bypass -File "%TEMP_PS1%"
)

if errorlevel 1 (
    echo.
    echo [ERROR] Installation ran into a problem. Please screenshot this window and share it with us.
    pause
    exit /b 1
)

echo.
echo All done! You can close this window and use the "MeetNote" icon on your Desktop anytime.
pause
