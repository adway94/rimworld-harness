"""Keeps an eye on the colony while a quiet turn runs, so that trouble does not wait for the next one."""

from __future__ import annotations

from typing import Any

import httpx

from rimharness import engine

SERIOUS = ("high", "critical")
HURT = 0.15  # of their health, lost since the turn began
HUNGRY = 0.12  # of a full stomach

_before: dict[str, Any] = {}


def _now() -> dict[str, Any]:
    people = {str(c["name"]): c for c in engine.game("GET", "/api/v1/colonists", 10) or []}
    alerts = engine.game("GET", "/api/v1/ui/alerts?map_id=0", 10) or []
    return {"health": {n: float(c.get("health", 1)) for n, c in people.items()},
            "hungry": {n for n, c in people.items() if float(c.get("hunger", 1)) < HUNGRY},
            "alerts": {str(a.get("label")) for a in alerts if str(a.get("priority")).lower() in SERIOUS}}


def start() -> None:
    _before.clear()
    try:
        _before.update(_now())
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass  # without a first look the turn simply runs its time


def trouble() -> str:
    """What went wrong since the turn started running, or nothing."""
    if not _before:
        return ""
    try:
        now = _now()
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return ""
    if gone := _before["health"].keys() - now["health"].keys():
        return f"{', '.join(sorted(gone))} is no longer with the colony"
    for name, health in now["health"].items():
        if health < _before["health"].get(name, 1) - HURT:
            return f"{name} is hurt"
    if hungry := now["hungry"] - _before["hungry"]:
        return f"{', '.join(sorted(hungry))} is starving"
    return next(iter(sorted(now["alerts"] - _before["alerts"])), "")
