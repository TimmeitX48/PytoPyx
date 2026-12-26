@echo off
setlocal
cd /d "%~dp0"
set "PY=python"
if exist "..\..\.venv\Scripts\python.exe" set "PY=..\..\.venv\Scripts\python.exe"
if not exist "flow.pyd" if exist "..\..\dist\pytopyx\pytopyx.exe" (
    "..\..\dist\pytopyx\pytopyx.exe" build flow.py -o . --exact
)
"%PY%" -c "import sys,site,runpy; sys.path.extend(site.getsitepackages([sys.base_prefix])); runpy.run_path('run.py',run_name='__main__')" %*
if errorlevel 1 pause
