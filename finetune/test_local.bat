@echo off
chcp 65001 >nul
"E:\envs\toneft\python.exe" "%~dp0test_local.py" %*
if errorlevel 1 pause
