@echo off
REM ============================================================================
REM BaoStock Windows launcher
REM Usage: baostock_download.bat <command> [options]
REM Commands: init | full | update | check | status | logs | help
REM
REM Default Python is python3.10 env. Edit PYTHON below to change it.
REM ============================================================================
setlocal

set "PYTHON=C:\Users\czy20\miniconda3\envs\py3.11\python.exe"
set "SCRIPT_DIR=%~dp0"
set "RUNNER=%SCRIPT_DIR%scripts\win_runner.py"

REM 切换到 UTF-8 代码页，避免中文输出乱码
chcp 65001 >nul

if not exist "%PYTHON%" (
    echo [ERROR] Python not found: %PYTHON%
    echo Please edit the PYTHON variable at the top of this file.
    pause
    exit /b 1
)

"%PYTHON%" "%RUNNER%" %*

echo.
echo [DONE] exit code: %errorlevel%
pause
exit /b %errorlevel%
