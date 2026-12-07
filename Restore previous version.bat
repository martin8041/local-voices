@echo off
title Local Voices - restore previous version
cd /d "%~dp0"
echo This puts back the files from before the most recent update (settings and voices are kept).
choice /m "Continue"
if errorlevel 2 exit /b
runtime\venv\Scripts\python.exe -I app\updater.py restore "%~dp0."
pause
