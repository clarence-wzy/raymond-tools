@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" app.py %*
) else (
    where py >nul 2>nul
    if errorlevel 1 (
        python app.py %*
    ) else (
        py -3 app.py %*
    )
)
set net_tools_status=%errorlevel%
if not "%net_tools_status%"=="0" pause
exit /b %net_tools_status%
