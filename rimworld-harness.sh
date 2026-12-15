#!/bin/sh
# Start RimWorld Harness after python3 install.py
cd "$(dirname "$0")" || exit 1
PYTHONPATH="$PWD/src" PYTHONUTF8=1 exec RLE/.venv/bin/python -m rimharness.app "$@"
