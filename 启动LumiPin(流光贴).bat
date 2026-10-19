@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PYTHONW_PATH=%APPDATA%\uv\python\cpython-3.12-windows-x86_64-none\pythonw.exe"
set "PYTHON_FALLBACK=%USERPROFILE%\.local\bin\python3.12.exe"

if exist "%PYTHONW_PATH%" (
    set "PY_EXE=%PYTHONW_PATH%"
) else if exist "%PYTHON_FALLBACK%" (
    set "PY_EXE=%PYTHON_FALLBACK%"
) else (
    set "PY_EXE=pythonw.exe"
)

if "%~1"=="" (
    "%PY_EXE%" "main.py" --quit >nul 2>&1
    start "" "%PY_EXE%" "main.py"
) else (
    start "" "%PY_EXE%" "main.py" %*
)
