#!/usr/bin/env bash
# Start Spendfolio at https://127.0.0.1:5000 (sets up the virtual environment on first run)
set -euo pipefail
cd "$(dirname "$0")"
if ! .venv/bin/python -c "import flask" 2>/dev/null; then
  python3 -m venv .venv
  .venv/bin/pip install -e .
fi
exec .venv/bin/python app.py
