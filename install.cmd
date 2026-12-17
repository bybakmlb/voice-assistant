@echo off
chcp 65001 >nul
title Voice Chat Setup
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo Installation failed ^(code %RC%^). Read the messages above.
    pause
)
exit /b %RC%
