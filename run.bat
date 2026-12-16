@echo off
rem Ejecuta el reporte. Úsalo también para programarlo en el Programador de tareas de Windows.
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
python -m bpo_automation %*
exit /b %errorlevel%
