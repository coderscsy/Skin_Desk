@echo off
setlocal
chcp 65001 >nul
title Skin Desk
cd /d "%~dp0"
if exist "runtime\python.exe" goto portable
if exist ".venv\Scripts\python.exe" goto localenv
where py >nul 2>nul
if not errorlevel 1 goto pylauncher
where python >nul 2>nul
if not errorlevel 1 goto systempython
echo Download and fully extract the Windows portable ZIP:
echo https://github.com/coderscsy/Skin_Desk/releases/latest
if /i "%~1"=="--check" exit /b 1
pause
exit /b 1
:portable
"runtime\python.exe" -X utf8 "launcher.py" %*
goto finish
:localenv
".venv\Scripts\python.exe" -X utf8 "launcher.py" %*
goto finish
:pylauncher
py -3 -X utf8 "launcher.py" %*
goto finish
:systempython
python -X utf8 "launcher.py" %*
:finish
set "RESULT=%ERRORLEVEL%"
if /i "%~1"=="--check" exit /b %RESULT%
if not "%RESULT%"=="0" pause
exit /b %RESULT%
