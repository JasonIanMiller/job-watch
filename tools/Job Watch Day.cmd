@echo off
rem Opens today's Job Watch page in the browser. Read-only. See README, "The day report".
cd /d "%~dp0.."
"%LOCALAPPDATA%\job-watch\venv\Scripts\python.exe" -B -m jobwatch.day %*
if errorlevel 1 pause
