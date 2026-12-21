@echo off
setlocal
cd /d "%~dp0"
python -X utf8 tools\try_play.py
if errorlevel 1 pause
