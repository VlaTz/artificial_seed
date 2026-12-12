@echo off
rem Double-click launcher: runs start.ps1 regardless of the script execution policy.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
