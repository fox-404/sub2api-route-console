@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Model Route Console (debug console)
"D:\program\anaconda\python.exe" channel_controller.py --no-auto
echo.
echo Program exited.
pause >nul
