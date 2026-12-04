@echo off
chcp 65001 >nul
"E:\envs\toneft\python.exe" "%~dp0ask.py" %*
if errorlevel 1 pause
