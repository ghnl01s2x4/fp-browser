@echo off
cd /d "%~dp0.."
python -m fpbrowser ui --host 127.0.0.1 --port 9322 %*
