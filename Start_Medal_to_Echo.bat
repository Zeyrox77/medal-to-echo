@echo off
setlocal
cd /d "%~dp0"

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0main.py"
    exit /b 0
)

where python >nul 2>nul
if %errorlevel%==0 (
    python "%~dp0main.py"
    if %errorlevel% neq 0 pause
    exit /b %errorlevel%
)

echo Python 3.11+ was not found on PATH. Please install Python and try again.
pause
exit /b 1
