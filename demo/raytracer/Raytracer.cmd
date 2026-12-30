@echo off
setlocal
cd /d "%~dp0"
set "PY=python"
if exist "..\..\.venv\Scripts\python.exe" set "PY=..\..\.venv\Scripts\python.exe"
if not exist "rays.pyd" if exist "..\..\dist\pytopyx\pytopyx.exe" (
    "..\..\dist\pytopyx\pytopyx.exe" build rays.py -o . --no-ccache
)
"%PY%" run.py %*
if errorlevel 1 pause
