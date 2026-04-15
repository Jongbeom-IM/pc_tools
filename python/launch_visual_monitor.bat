@echo off
title SAME70 Multi-Port Visual Monitor
echo ========================================
echo  SAME70-XPLD Multi-Port Visual Monitor
echo ========================================
echo.

cd /d "%~dp0"

REM Check if Python is available
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python is not installed or not in PATH.
    echo Please install Python 3.8+ and try again.
    pause
    exit /b 1
)

echo Starting Visual Monitor...
echo.

start "" pythonw same70_multiport_monitor_v2.py
exit
