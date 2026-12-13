@echo off
cd /d "%~dp0"
python bodycam_stock.py %*
if errorlevel 1 pause
