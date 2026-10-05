#!/usr/bin/env bash
# Opens the Crypto Scanner Manager window (manages the Pi over SSH).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
if [ ! -x "venv/bin/python" ]; then
  echo "No venv found. Run this first: python3 install.py"
  exit 1
fi
exec ./venv/bin/python manager_gui.py
