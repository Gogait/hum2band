@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PYEXE="
if exist "%~dp0python311\python.exe" set "PYEXE=%~dp0python311\python.exe"
if not defined PYEXE if exist "%~dp0.venv\Scripts\python.exe" set "PYEXE=%~dp0.venv\Scripts\python.exe"
if not defined PYEXE for /f "delims=" %%i in ('py -3.11 -c "import sys;print(sys.executable)" 2^>nul') do if not defined PYEXE set "PYEXE=%%i"
if not defined PYEXE for /f "delims=" %%i in ('python -c "import sys;print(sys.executable)" 2^>nul') do if not defined PYEXE set "PYEXE=%%i"

if not defined PYEXE (
    echo [错误] 未找到可用的 Python。请先运行：
    echo        powershell -ExecutionPolicy Bypass -File scripts\setup_assets.ps1
    pause
    exit /b 1
)

"%PYEXE%" -E -s "%~dp0src\gui.py"
if errorlevel 1 (
    echo.
    echo [提示] 界面异常退出，详情见 out\界面日志.txt
    pause
)
