@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
"%SystemRoot%\System32\where.exe" /q py.exe
if errorlevel 1 goto use_python
rem Probe in a child shell so a python.cmd shim returns control here.
"%SystemRoot%\System32\cmd.exe" /d /c python -S -c "import sys; sys.exit(sys.version_info[:2] < (3, 11))" >nul 2>nul
if not "%errorlevel%"=="0" goto use_launcher

:use_python
python "%~dp0pf-server.py" %*
exit /b %errorlevel%

:use_launcher
py -3 "%~dp0pf-server.py" %*
exit /b %errorlevel%
