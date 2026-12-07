@echo off
setlocal
set "MF_PYTHON=%~dp0..\..\venv\Scripts\python.exe"
if not exist "%MF_PYTHON%" (
    echo NPPS4 venv Python was not found.
    pause
    exit /b 1
)
"%MF_PYTHON%" "%~dp0editor.py"
if errorlevel 1 pause
