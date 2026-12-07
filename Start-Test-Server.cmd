@echo off
setlocal
title NPPS4 Test Server and Public Entrances
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start-local-test.ps1"
set "launcher_exit=%errorlevel%"
echo.
pause
exit /b %launcher_exit%
