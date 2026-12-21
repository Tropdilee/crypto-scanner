@echo off
rem Crypto scanner installer for Windows: double-click this file.
rem Finds Python 3.9 or newer and runs install.py, which asks the rest.
setlocal
cd /d "%~dp0"
set "PY="
rem A Python on PATH first, then the py launcher. The Microsoft Store Python is
rem skipped: it keeps registry changes to itself, so starting at login would not work.
for /f "delims=" %%p in ('where python 2^>nul') do if not defined PY call :try "%%p"
if not defined PY call :trylauncher
if not defined PY goto :nopython
echo Using Python: %PYNAME%
echo.
%PY% install.py %*
set "RESULT=%ERRORLEVEL%"
echo.
if "%RESULT%"=="0" echo Next time, open the manager window with run_manager.bat
goto :end

:try
echo %~1| findstr /i "WindowsApps" >nul && goto :eof
"%~1" -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 || goto :eof
set PY="%~1"
set "PYNAME=%~1"
goto :eof

:trylauncher
where py >nul 2>&1 || goto :eof
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 || goto :eof
set "PY=py -3"
set "PYNAME=py -3 (the Python launcher)"
goto :eof

:nopython
set "RESULT=1"
echo No suitable Python found. The scanner needs Python 3.9 or newer from python.org.
echo (A Python from the Microsoft Store does not work: it cannot start the scanner at login.)
echo.
where winget >nul 2>&1 || goto :manual
choice /m "Install Python 3.13 from python.org now, with winget"
if errorlevel 2 goto :manual
winget install --exact --id Python.Python.3.13 --scope user --accept-package-agreements
echo.
echo Done. Close this window and double-click install.bat again.
goto :end

:manual
echo Download it from https://www.python.org/downloads/ and install it with the default
echo options, then double-click install.bat again.

:end
rem Keep the window open, so the result can be read. CI sets CI=true and skips this.
if not defined CI pause
exit /b %RESULT%
