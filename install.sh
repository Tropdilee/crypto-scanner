#!/usr/bin/env bash
# Crypto scanner installer for Linux (and macOS from a terminal): ./install.sh
# Finds Python 3.9 or newer and runs install.py, which asks the rest.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1

suitable() {
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1
}

PY=""
if [ "$(uname)" = Darwin ]; then
  # /usr/bin/python3 on a Mac is a stub that pops up an Xcode download unless the
  # command line tools are installed, so try it last and only when they are.
  candidates=("$(command -v python3 2>/dev/null)"
              /Library/Frameworks/Python.framework/Versions/Current/bin/python3
              /opt/homebrew/bin/python3 /usr/local/bin/python3)
  xcode-select -p >/dev/null 2>&1 && candidates+=(/usr/bin/python3)
  for p in "${candidates[@]}"; do
    [ -n "$p" ] && [ -x "$p" ] || continue
    [ "$p" = /usr/bin/python3 ] && ! xcode-select -p >/dev/null 2>&1 && continue
    if suitable "$p"; then PY="$p"; break; fi
  done
else
  for p in python3 python; do
    if command -v "$p" >/dev/null 2>&1 && suitable "$p"; then PY="$(command -v "$p")"; break; fi
  done
fi

if [ -z "$PY" ]; then
  echo "No suitable Python found. The scanner needs Python 3.9 or newer."
  if [ "$(uname)" = Darwin ]; then
    echo "Download it from https://www.python.org/downloads/ and install it,"
  else
    echo "On Debian, Ubuntu or Raspberry Pi OS: sudo apt install python3 python3-venv python3-tk"
    echo "Elsewhere, use your package manager,"
  fi
  echo "then run this installer again."
  status=1
else
  echo "Using Python: $PY ($("$PY" -c 'import platform; print(platform.python_version())'))"
  echo
  "$PY" install.py "$@"
  status=$?
fi

# Opened by double-click (install.command): keep the window open so it can be read.
if [ -n "${KEEP_OPEN:-}" ] && [ -t 0 ] && [ -z "${CI:-}" ]; then
  echo
  read -r -p "Press Enter to close this window." _
fi
exit "$status"
