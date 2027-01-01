@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo Missing SpendGuard Python environment. See README.md.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -B -E -s "scripts\interview.py"
if errorlevel 1 (
  echo Startup failed. See docs or try scripts\interview.py --port 8057.
  pause
  exit /b 1
)
