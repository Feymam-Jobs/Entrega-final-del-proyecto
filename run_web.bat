@echo off
rem Inicia BPO Decision Platform 2.0 en modo desarrollo local.
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
python -m uvicorn bpo_automation.web.app:app --reload --host 127.0.0.1 --port 8000
