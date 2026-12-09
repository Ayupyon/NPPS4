@echo off
setlocal
cd /d "%~dp0"

if defined VIRTUAL_ENV (
    set "PYTHON=%VIRTUAL_ENV%\Scripts\python.exe"
) else if exist "venv\Scripts\python.exe" (
    set "PYTHON=venv\Scripts\python.exe"
) else (
    set "PYTHON=.venv\Scripts\python.exe"
)

if not exist "%PYTHON%" (
    echo Cannot find the NPPS4 Python virtual environment.
    exit /b 1
)

"%PYTHON%" -m npps4.run.admin_api
exit /b %errorlevel%
