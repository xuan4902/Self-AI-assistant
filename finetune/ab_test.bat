@echo off
chcp 65001 >nul
cd /d "%~dp0"
"E:\envs\toneft\python.exe" "%~dp0ab_test.py" %*
if errorlevel 1 pause
