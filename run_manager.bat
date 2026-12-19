@echo off
rem Opens the Crypto Scanner Manager window.
cd /d "%~dp0"
if not exist "venv\Scripts\pythonw.exe" (
  echo Not installed yet. Run this first:  py install.py
  pause
  exit /b 1
)
start "" "venv\Scripts\pythonw.exe" manager_gui.py
