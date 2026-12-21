@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Painel Web - Monitor OLX + Gemini
echo Abrindo Painel OLX em http://127.0.0.1:8000 ...
".\.venv\Scripts\python.exe" dashboard.py
pause
