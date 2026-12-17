#!/bin/bash
# One-time setup: creates a Python virtual environment, installs dependencies,
# and downloads the Chromium browser Playwright uses.
set -e
cd "$(dirname "$0")"
PY=python3
if ! command -v $PY >/dev/null 2>&1; then
  echo "Python 3 is not installed. Install it from https://www.python.org/downloads/macos/ and run this again."
  exit 1
fi
$PY -m venv .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
echo
# The app window uses pywebview (macOS built-in WebKit). If it can't be installed,
# the app still works in a Chrome/Edge app window or your browser.
.venv/bin/pip install "pywebview>=5.0" || echo "Note: pywebview not installed; the app will open in a browser window instead."
echo
echo "Setup done."
echo "  App:          double-click \"Form Submitter.app\" (or run ./gui.sh)"
echo "  Command line: edit config.yaml, put your sites in sites.csv, then run ./run.sh"
