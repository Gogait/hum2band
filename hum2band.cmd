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

if "%~1"=="" (
    echo 用法：把乐谱文件直接拖到这个文件上
    echo       支持格式：图片(PNG/JPG)、PDF、MusicXML(.musicxml/.xml/.mxl)、MIDI(.mid)、简谱(.txt)
    echo       或命令行：hum2band.cmd examples\小星星.txt
    echo       图形界面：双击 界面.cmd
    pause
    exit /b 1
)

echo 正在处理乐谱并生成伴奏：%~nx1
"%PYEXE%" -E -s "%~dp0src\cli.py" "%~1" -o "%~dp0out\%~n1" --analyze
if errorlevel 1 (
    echo.
    echo [失败] 看上面的提示
    pause
    exit /b 1
)

echo.
echo [完成] out\%~n1.mp3
echo 想要图形界面：双击 界面.cmd
pause
