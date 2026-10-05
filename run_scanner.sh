#!/usr/bin/env bash
# Starts the desktop scanner on Ubuntu or macOS. Stop with Ctrl+C.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
if [ ! -x "venv/bin/python" ]; then
  echo "No venv found. Run this first: python3 install.py"
  exit 1
fi
exec ./venv/bin/python scanner_desktop.py
