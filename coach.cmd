@echo off
cd /d "%~dp0"
python -m usagenotes coach --open
if errorlevel 1 pause
