@echo off
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"
python tronclass_deadlines.py %*
if errorlevel 1 pause
