@echo off
setlocal
cd /d "%~dp0.." || exit /b 1
chcp 65001 >nul
set PYTHONUTF8=1
if not exist ".venv\Scripts\python.exe" (
    echo Сначала запустите start.bat для установки компонентов окна.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" tests\gui_demo.py
if errorlevel 1 (
    pause
    exit /b 1
)
