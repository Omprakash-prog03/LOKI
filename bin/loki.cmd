@echo off
rem LOKI launcher for Windows: runs the local checkout without installing.
rem   bin\loki.cmd            open the desktop window (needs PySide6)
rem   bin\loki.cmd start      start the engine in the background
rem   bin\loki.cmd run        engine + browser interface
rem   bin\loki.cmd doctor     check the installation
setlocal
set "REPO_ROOT=%~dp0.."
where python >nul 2>nul
if errorlevel 1 (
  echo LOKI needs Python 3.9 or newer. Install it from https://www.python.org/downloads/ and run this again.
  exit /b 1
)
set "PYTHONPATH=%REPO_ROOT%;%PYTHONPATH%"
python -m loki %*
