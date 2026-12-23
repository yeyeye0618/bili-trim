@echo off
rem ===================================================================
rem  One-click build: double-click to make dist\bili-trim.exe.
rem
rem  Same steps as .github/workflows/release-exe.yml:
rem    1. pip install -r requirements.txt pyinstaller
rem    2. python setup.py --exe --yes
rem  The packages must be in the SAME Python that runs PyInstaller,
rem  otherwise the exe builds fine but cannot start.
rem
rem  Pure ASCII, no chcp, CRLF line endings: see bili-trim.bat for why.
rem ===================================================================

cd /d "%~dp0"
setlocal

rem Prefer the interpreter setup.py recorded, same as bili-trim.bat.
set "PY="
set "PYFILE="
if exist python-path.txt set /p PYFILE=<python-path.txt
if defined PYFILE if exist "%PYFILE%" set PY="%PYFILE%"
if defined PY goto build

where py >nul 2>&1
if %errorlevel%==0 set "PY=py -3"
if defined PY goto build
where python >nul 2>&1
if %errorlevel%==0 set "PY=python"
if defined PY goto build
goto nopython

:build
set PYTHONUTF8=1

echo.
echo   [1/2] pip install -r requirements.txt pyinstaller
echo.
%PY% -m pip install --disable-pip-version-check -r requirements.txt pyinstaller
if errorlevel 1 goto failed

echo.
echo   [2/2] python setup.py --exe --yes
echo.
%PY% setup.py --exe --yes
if errorlevel 1 goto failed

rem Show the result in Explorer, with the exe selected.
if exist dist\bili-trim.exe explorer /select,"%~dp0dist\bili-trim.exe"
echo.
pause
exit /b 0

:failed
echo.
echo   Build failed. See the messages above.
echo   If dist\bili-trim.exe is still open, close it and run this again.
echo.
pause
exit /b 1

:nopython
echo.
echo   Python not found. Install it, then double-click this file again.
echo.
echo       winget install -e --id Python.Python.3.12
echo.
pause
exit /b 1
