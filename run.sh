#!/bin/bash
# Run the form submitter. Extra options are passed through, e.g.:
#   ./run.sh --dry-run          fill forms, take screenshots, do NOT submit
#   ./run.sh --live             actually submit (check dry-run screenshots first!)
#   ./run.sh --headed           show the browser window
#   ./run.sh --input other.csv --limit 20
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "Not set up yet. Run ./setup.sh first."
  exit 1
fi
# Keeps the Mac awake while the run is going (caffeinate ships with macOS).
if command -v caffeinate >/dev/null 2>&1; then
  exec caffeinate -i .venv/bin/python form_submitter.py "$@"
else
  exec .venv/bin/python form_submitter.py "$@"
fi
