@echo off
cd /d "%~dp0"
if not exist "venv\Scripts\python.exe" (
  echo No venv found. Create one first with:
  echo   python -m venv venv
  echo   venv\Scripts\pip install requests websocket-client python-dotenv plyer
  pause
  exit /b 1
)
venv\Scripts\python.exe scanner_desktop.py
REM Keep the window open if the script stops or crashes, so you can read the error.
pause
