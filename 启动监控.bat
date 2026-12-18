@echo off
setlocal
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [1/2] Creating virtual environment...
  python -m venv .venv
  if errorlevel 1 goto :fail
)

"%PY%" -c "import mss, PIL" >nul 2>nul
if errorlevel 1 (
  echo [2/2] Installing dependencies...
  "%PY%" -m pip install -r requirements.txt
  if errorlevel 1 goto :fail
)

"%PY%" server.py %*
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
echo Start failed. Check Python and network, then run this file again.
pause
exit /b 1
