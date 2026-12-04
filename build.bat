@echo off
REM 打包成單一 exe：dist\AI-Resource-Monitor.exe
pip install -r requirements.txt || exit /b 1
python -m PyInstaller --noconfirm --onefile --noconsole --name AI-Resource-Monitor --icon icon.ico --add-data "index.html;." ai_monitor.py
