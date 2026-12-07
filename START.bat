@echo off
setlocal EnableDelayedExpansion
title Local Voices
cd /d "%~dp0"
rem Remember where this copy lives, so an update package can find it without asking.
if not exist "%LOCALAPPDATA%\LocalVoices" mkdir "%LOCALAPPDATA%\LocalVoices" >nul 2>&1
> "%LOCALAPPDATA%\LocalVoices\install.txt" echo %~dp0

if not exist runtime\installed.ok (
  echo First run: setting everything up inside this folder.
  echo About 6 GB to download, usually 10-20 minutes. You only do this once.
  echo.
  powershell -NoProfile -ExecutionPolicy Bypass -File setup\setup.ps1
  if errorlevel 1 (
    echo.
    echo Setup did not finish. Fix the problem above and run START.bat again; it picks up where it stopped.
    pause
    exit /b 1
  )
)
if exist runtime\needs-setup (
  echo Finishing an update...
  powershell -NoProfile -ExecutionPolicy Bypass -File setup\setup.ps1
  if errorlevel 1 (
    echo.
    echo The update's setup step failed. Run "Restore previous version.bat" to go back, or fix the problem above and start again.
    pause
    exit /b 1
  )
  del runtime\needs-setup >nul 2>&1
)

echo Starting Local Voices. The dashboard opens in your browser when it's ready.
echo Keep this window open while streaming. Close it to stop.
echo.
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "for($i=0;$i -lt 120;$i++){try{if((Invoke-WebRequest http://127.0.0.1:7861/__local/ping -UseBasicParsing -TimeoutSec 2).StatusCode -eq 200){Start-Process 'http://127.0.0.1:7861/__local/';break}}catch{}; Start-Sleep 1}"

set crashes=0
:run
runtime\venv\Scripts\python.exe app\server.py
set code=%errorlevel%
if "%code%"=="0" goto done
if "%code%"=="3" goto done
if "%code%"=="76" exit
if "%code%"=="75" (
  echo.
  echo The graphics card had a problem ^(often a game crash or driver reset^). Restarting the voices...
  timeout /t 5 /nobreak >nul
  goto run
)
set /a crashes+=1
if !crashes! leq 3 (
  echo.
  echo Local Voices stopped unexpectedly ^(code %code%^). Restarting in 5 seconds... ^(details in data\server.log^)
  timeout /t 5 /nobreak >nul
  goto run
)
echo.
echo Local Voices keeps crashing. Send data\server.log to whoever set this up.

:done
echo.
echo Local Voices stopped.
pause
