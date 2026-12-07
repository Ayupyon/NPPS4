@echo off
setlocal
title NPPS4 Stop Alternate Entrance
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\manage-alternate-tunnel.ps1" -Action Stop
set "result=%errorlevel%"
echo.
pause
exit /b %result%
