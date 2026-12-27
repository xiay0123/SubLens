@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if "%~1"=="" (
    echo Drag the video file here and press Enter:
    set /p "VIDEO="
) else (
    set "VIDEO=%~1"
)
if "%VIDEO%"=="" goto :end

echo.
python -m sublens run "%VIDEO%" --bilingual
echo.
if errorlevel 1 echo Run failed. See the error message above.
echo Press any key to exit...
pause >nul

:end
endlocal
