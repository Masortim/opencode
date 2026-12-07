@echo off
setlocal DisableDelayedExpansion
REM Do not use SHIFT + %%*: cmd.exe does not remove shifted arguments from %%*.
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
exit /b %ERRORLEVEL%
