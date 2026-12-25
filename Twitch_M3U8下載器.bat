@echo off
rem Launcher only (keep this file ASCII). Program: main.py + vodlib
chcp 65001 >nul
where python >nul 2>&1 || goto nopython
python -c "import sys, tkinter; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 || goto nopython
start "" pythonw "%~dp0main.py"
exit /b 0

:nopython
echo [ERROR] Python 3.10 or newer (with tkinter) was not found.
echo Install it from https://www.python.org/downloads/ and try again.
pause
exit /b 1
