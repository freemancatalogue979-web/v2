@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo ============================================================
echo  Fixiis Windows updater - smooth streaming build
echo ============================================================
echo.
echo Close the running Fixiis server before continuing.
echo.
pause

git rev-parse --is-inside-work-tree >nul 2>&1
if errorlevel 1 (
    echo This folder is not a Git checkout. Re-clone the repository first.
    goto :fail
)

echo [1/5] Downloading the latest branch...
git pull --ff-only origin arena/a64a7d95-v2
if errorlevel 1 goto :fail

set "PY=%CD%\.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo Missing %PY%
    echo Create the project virtualenv first, then run this file again.
    goto :fail
)

echo [2/5] Installing Python dependencies, including Pillow...
"%PY%" -m pip install -r requirements.txt
if errorlevel 1 goto :fail

echo [3/5] Verifying Pillow and OpenCV imports...
"%PY%" -c "import PIL; print('Pillow', PIL.__version__)"
if errorlevel 1 goto :fail
"%PY%" -c "import cv2; print('OpenCV', cv2.__version__)"
if errorlevel 1 goto :fail

echo [4/5] Installing the Playwright Chromium fallback browser...
"%PY%" -m playwright install chromium
if errorlevel 1 (
    echo WARNING: Playwright Chromium install failed. SeleniumBase can still run.
)

echo [5/5] Confirming the checked-out revision...
git log -1 --oneline

echo.
echo Update complete. Start Fixiis with:
echo   "%PY%" main.py
echo.
echo In the browser, do a hard refresh with Ctrl+F5 so the updated client loads.
pause
exit /b 0

:fail
echo.
echo Update failed. Read the error above; the old server was not restarted.
pause
exit /b 1
