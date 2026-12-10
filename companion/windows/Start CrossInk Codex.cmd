@echo off
setlocal
cd /d "%~dp0"
python -B bridge.py %*
if errorlevel 1 pause
