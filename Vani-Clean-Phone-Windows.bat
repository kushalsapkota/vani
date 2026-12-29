@echo off
setlocal EnableExtensions EnableDelayedExpansion
title Vani Clean Phone
rem Opens the Vani phone page in its own Chrome or Edge window.
rem Usage: Vani-Clean-Phone-Windows.bat [server]
rem The server is remembered. Run with "reset" to choose another one.

set "CFG_DIR=%LOCALAPPDATA%\VaniCleanPhone"
set "CFG_FILE=%CFG_DIR%\server.txt"
set "CHECK_FILE=%TEMP%\vani-server-%RANDOM%%RANDOM%.txt"
set "VANI_HOST="

if /i "%~1"=="reset" (
  del /q "%CFG_FILE%" >nul 2>&1
) else if not "%~1"=="" (
  set "VANI_HOST=%~1"
) else if exist "%CFG_FILE%" (
  set /p VANI_HOST=<"%CFG_FILE%"
)
if defined VANI_HOST goto check

:ask
set "VANI_HOST="
set /p "VANI_HOST=Vani server IP or name (Enter for localhost): "
if not defined VANI_HOST set "VANI_HOST=localhost"

:check
rem Letters, digits, dots and hyphens only. Checked through a file, so nothing
rem typed here can be run as a command.
>"%CHECK_FILE%" echo(!VANI_HOST!
findstr /r /x /c:"[A-Za-z0-9][A-Za-z0-9.-]*" "%CHECK_FILE%" >nul 2>&1
set "BAD=!ERRORLEVEL!"
del /q "%CHECK_FILE%" >nul 2>&1
if not "!BAD!"=="0" (
  echo.
  echo That is not a valid server name or IP address. Example: 192.168.1.10
  echo Do not type https:// or a port number.
  echo.
  goto ask
)

if /i "!VANI_HOST!"=="localhost" (
  set "TARGET_URL=http://localhost:8080/phone"
) else if "!VANI_HOST!"=="127.0.0.1" (
  set "TARGET_URL=http://127.0.0.1:8080/phone"
) else (
  set "TARGET_URL=https://!VANI_HOST!:8443/phone"
)

if not exist "%CFG_DIR%" mkdir "%CFG_DIR%" >nul 2>&1
>"%CFG_FILE%" echo(!VANI_HOST!

for %%B in (
  "%ProgramFiles%\Google\Chrome\Application\chrome.exe"
  "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
  "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
  "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
  "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
) do (
  if exist "%%~B" (
    start "" "%%~B" "--app=!TARGET_URL!"
    exit /b 0
  )
)
start "" "!TARGET_URL!"
exit /b 0
