@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0esp32-ota.ps1" %*
exit /b %ERRORLEVEL%
