@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PY=
py -3 -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1 && set PY=py -3
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1 && set PY=python
if not defined PY (
  echo Python 3.11 or newer is required.
  echo Install it from https://www.python.org/downloads/
  echo Check "Add python.exe to PATH" during setup, then run this again.
  pause
  exit /b 1
)
%PY% collector.py --status
pause
