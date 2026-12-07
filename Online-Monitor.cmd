@echo off
setlocal
cd /d "%~dp0"
start "" "%~dp0venv\Scripts\pythonw.exe" "%~dp0tools\online_monitor.pyw"
exit /b
