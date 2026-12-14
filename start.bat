@echo off
cd /d %~dp0
if "%HOST%"=="" set HOST=127.0.0.1
if not exist .venv ( python -m venv .venv && .venv\Scripts\pip install -r requirements.txt )
start http://127.0.0.1:8000
.venv\Scripts\python -m uvicorn app.main:app --host %HOST% --port 8000 --reload --reload-dir app
