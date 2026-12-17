@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title SoulMate

set "PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"

set "OPEN_FLAG="
if "%~1"=="" set "OPEN_FLAG=--open"

echo Starting SoulMate ... press Ctrl+C to stop.
"%PYTHON%" -m soulmate %OPEN_FLAG% %*
set "CODE=%ERRORLEVEL%"
echo.
if "%CODE%"=="0" (
  echo SoulMate stopped.
) else (
  echo SoulMate exited with code %CODE%.
  echo Check that Python and the dependencies are installed, and that the port is free.
)
pause
exit /b %CODE%
