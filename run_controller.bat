@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Model Route Console
echo ====================================================
echo  Model Route Console (GUI, no popup)
echo  Starting... A control window will open.
echo ====================================================
"D:\program\anaconda\pythonw.exe" channel_controller.py
if errorlevel 1 (
    echo.
    echo Start failed. Use run_controller_debug.bat to see the error.
    pause
)
