@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" "%~dp0voice_chat.py" %*
) else (
    python "%~dp0voice_chat.py" %*
)
echo.
pause
