@echo off
setlocal
title NPPS4 Alternate Entrance
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\manage-alternate-tunnel.ps1" -Action Start
set "result=%errorlevel%"
echo.
pause
exit /b %result%
