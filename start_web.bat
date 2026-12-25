@echo off
title YouTube Downloader Pro
color 0B
cd /d "%~dp0"

echo ========================================================
echo         YouTube Downloader Pro (Web UI Launcher)
echo ========================================================
echo.

where python >nul 2>&1
if %ERRORLEVEL% NEQ 0 (
    color 0C
    echo [ERROR] Python was not found in your system PATH.
    echo Please install Python 3.9+ from https://www.python.org/
    pause
    exit /b 1
)

echo [INFO] Checking Python dependencies...
python -m pip install -r requirements.txt --quiet --disable-pip-version-check --no-warn-script-location
if %ERRORLEVEL% NEQ 0 (
    echo [WARN] Could not install dependencies. Trying to start anyway...
)

rem YouTube changes often: keep yt-dlp, its challenge solver and Deno up to date.
echo [INFO] Updating yt-dlp for the latest YouTube changes...
python -m pip install --upgrade "yt-dlp[default,deno]" --quiet --disable-pip-version-check --no-warn-script-location
if %ERRORLEVEL% NEQ 0 (
    echo [WARN] Could not update yt-dlp ^(offline?^). Using the installed version.
)

echo.
echo [INFO] Starting web server ^& opening browser...
echo.

python app.py

pause
