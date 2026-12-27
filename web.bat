@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "PORT=%~1"
if "%PORT%"=="" set "PORT=8765"
echo Starting SubLens web UI at http://127.0.0.1:%PORT%/
python -m sublens web --port %PORT%
pause
