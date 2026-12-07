@echo off
title Local Voices - make an update
cd /d "%~dp0"
set /p CUR=<app\VERSION
echo Current version: %CUR%
set /p VER=New version number (e.g. 1.0.4):
if "%VER%"=="" exit /b
set /p NOTES=What's new (one line, shown to the streamer):
choice /m "Include voices they don't have yet (makes the file bigger; existing voices are never changed)"
set VOICES=
if not errorlevel 2 set VOICES=--voices
runtime\venv\Scripts\python.exe -I app\updater.py build %VER% %VOICES% "--notes=%NOTES%"
if errorlevel 1 ( pause & exit /b 1 )
> app\VERSION <nul set /p=%VER%
echo.
echo Done. In the dist folder:
echo   "Update Local Voices %VER%.bat"  - send this file (Discord DM is fine)
echo   "LocalVoices-update-%VER%.zip"   - the same file zipped, if Discord refuses the .bat
echo They double-click it (even straight from inside the zip). Nothing to extract.
start "" "%~dp0dist"
pause
