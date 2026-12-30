@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_local_tasks.ps1" %*
pause
