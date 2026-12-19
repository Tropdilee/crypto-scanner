@echo off
rem Runs the desktop scanner in this window. Stop it with Ctrl+C.
cd /d "%~dp0"
if not exist "venv\Scripts\python.exe" (
  echo Not installed yet. Run this first:  py install.py
  pause
  exit /b 1
)
venv\Scripts\python.exe scanner_desktop.py
rem Keep the window open if the scanner stops or crashes, so you can read the error.
pause
