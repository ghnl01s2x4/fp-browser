@echo off
cd /d "%~dp0.."
python -m fpbrowser serve --host 127.0.0.1 --port 9322 %*
