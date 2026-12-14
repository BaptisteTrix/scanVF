#!/usr/bin/env bash
cd "$(dirname "$0")"
[ -d .venv ] || { python3 -m venv .venv && .venv/bin/pip install -r requirements.txt; }
.venv/bin/python -m uvicorn app.main:app --host "${HOST:-127.0.0.1}" --port 8000 --reload --reload-dir app
