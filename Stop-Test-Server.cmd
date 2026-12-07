@echo off
setlocal
title NPPS4 Stop Server and Public Entrances
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop-local-test.ps1"
set "stop_exit=%errorlevel%"
echo.
pause
exit /b %stop_exit%
