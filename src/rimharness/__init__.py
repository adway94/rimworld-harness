"""RimWorld Harness: a terminal app where an AI runs your colony and you steer it."""

import os
from pathlib import Path

HOME = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("RIMHARNESS_DATA") or HOME / "data")
