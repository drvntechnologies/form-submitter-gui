#!/bin/bash
# Open the Form Submitter app (liquid glass GUI).
#   ./gui.sh                 native app window
#   ./gui.sh --browser       open in your default browser instead
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "First run: setting up (this can take a few minutes)..."
  ./setup.sh || { echo "Setup failed."; read -r -p "Press Return to close."; exit 1; }
fi
if command -v caffeinate >/dev/null 2>&1; then
  exec caffeinate -i .venv/bin/python gui_app.py "$@"
else
  exec .venv/bin/python gui_app.py "$@"
fi
