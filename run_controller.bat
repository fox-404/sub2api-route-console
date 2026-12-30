@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Model Route Console
echo ====================================================
echo  Model Route Console (GUI, no popup)
echo  Starting... A control window will open.
echo ====================================================
set "PYW=D:\program\anaconda\pythonw.exe"
if not exist "%PYW%" (
    where pythonw.exe >nul 2>nul
    if errorlevel 1 (
        echo Python not found. Install Python 3.10+ and run: pip install -r requirements.txt
        pause
        exit /b 1
    )
    set "PYW=pythonw.exe"
)
"%PYW%" channel_controller.py
if errorlevel 1 (
    echo.
    echo Start failed. Use run_controller_debug.bat to see the error.
    pause
)
