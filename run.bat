@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Setting up for the first time...
    python -m venv .venv
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
) else (
    rem Video sites change often; an old downloader stops working. Needs internet,
    rem and is skipped quietly when offline.
    echo Checking for downloader updates...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -U "yt-dlp[default]" 2>nul || echo   ^(could not check - continuing with the installed version^)
)
".venv\Scripts\python.exe" app.py
pause
