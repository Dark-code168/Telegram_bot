@echo off
cd /d "%~dp0"

set PY=py
%PY% --version >nul 2>nul || set PY=python
%PY% --version >nul 2>nul || goto nopython

echo Installing, please wait...
%PY% -m pip install -q --disable-pip-version-check -r requirements.txt || goto end
%PY% main.py
goto end

:nopython
echo Python is not installed. Install it from the page that opens, then run this file again.
start https://www.python.org/downloads/

:end
pause
