@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" app.py --open-browser
) else (
  py -3 app.py --open-browser
)
if errorlevel 1 (
  echo.
  echo Read the recovery command above.
  pause
  exit /b 1
)
