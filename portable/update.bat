@echo off
setlocal DisableDelayedExpansion
REM Check now for a newer portable release and update in place. Does not start the app.
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0update.ps1" %*
exit /b %ERRORLEVEL%
