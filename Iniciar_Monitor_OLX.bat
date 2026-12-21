@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Monitor de Oportunidades OLX + Gemini
echo Iniciando Monitor OLX + Gemini...
".\.venv\Scripts\python.exe" -u main.py
pause
