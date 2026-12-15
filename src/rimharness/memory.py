"""What the modules remember between turns, in one place.

Each module keeps its own memory where it uses it (what it saw of the base, the prisoners, the animals...), but registers
it here with how it starts. So it is plain to see what lasts from one turn to the next, and a test or a new run can start
from nothing with one call instead of resetting every variable.
"""

from __future__ import annotations

import copy
from collections import deque
from typing import Any, TypeVar

T = TypeVar("T")
_kept: list[tuple[Any, Any, str]] = []  # the object, how it started, and where it lives


def keep(start: T, where: str = "") -> T:
    """Register a module's memory with how it starts. It returns it, to be used as before."""
    _kept.append((start, copy.deepcopy(start), where))
    return start


def forget() -> None:
    """Every module's memory back to how it started, in place, so that whoever holds it sees the change."""
    for now, start, _ in _kept:
        fresh = copy.deepcopy(start)
        if isinstance(now, dict):
            now.clear()
            now.update(fresh)
        elif isinstance(now, (list, deque)):
            now.clear()
            now.extend(fresh)
        elif isinstance(now, set):
            now.clear()
            now.update(fresh)


def kept() -> list[str]:
    """Where each memory lives, as module.name."""
    return [where for _, _, where in _kept]
