#!/usr/bin/env bash
# Crypto scanner installer for macOS: double-click this file.
# The first time, macOS may refuse a downloaded file: right-click it, choose Open, then Open.
cd "$(dirname "$0")" || exit 1
KEEP_OPEN=1 exec /bin/bash ./install.sh "$@"
