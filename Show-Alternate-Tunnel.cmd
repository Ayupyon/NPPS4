@echo off
setlocal
title NPPS4 Alternate Address
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\manage-alternate-tunnel.ps1" -Action Status
set "result=%errorlevel%"
echo.
pause
exit /b %result%
