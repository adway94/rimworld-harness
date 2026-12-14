@echo off
title RimWorld Harness
set "PYTHONPATH=%~dp0src"
set "PYTHONUTF8=1"
"%~dp0RLE\.venv\Scripts\python.exe" -m rimharness.app
if errorlevel 1 pause
