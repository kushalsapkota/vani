@echo off
title Vani Clean Phone - Nepal Police
set /p VANI_IP="Enter Vani Server IP (e.g. 192.168.1.10 or localhost): "
if "%VANI_IP%"=="" set VANI_IP=localhost

if "%VANI_IP%"=="localhost" (
  set TARGET_URL=http://localhost:8080/phone
) else (
  set TARGET_URL=https://%VANI_IP%:8443/phone
)

if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" (
  start "" "%ProgramFiles%\Google\Chrome\Application\chrome.exe" --app=%TARGET_URL%
  exit /b
)
if exist "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" (
  start "" "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" --app=%TARGET_URL%
  exit /b
)
if exist "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe" (
  start "" "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe" --app=%TARGET_URL%
  exit /b
)
start "" %TARGET_URL%
