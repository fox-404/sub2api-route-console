@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Model Route Console (debug console)
set "PY=D:\program\anaconda\python.exe"
if not exist "%PY%" set "PY=python.exe"
"%PY%" channel_controller.py --no-auto
echo.
echo Program exited.
pause >nul
