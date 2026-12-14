"""The active quests, as the game reports them through RIMAPI, without its color markup.

    python -m rimharness.quests
"""

from __future__ import annotations

import re
import sys
from typing import Any

import httpx

from rimharness import engine

COLOR = re.compile(r"</?color(?:=[^>]*)?>")  # the opening tag carries the hex, the closing one does not


def active() -> list[dict[str, Any]]:
    """What the game is asking right now; [] when the game does not answer."""
    try:
        data = engine.game("GET", "/api/v1/quests?map_id=0", 6) or {}
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return []
    out = []
    for q in data.get("active_quests") or []:
        if not isinstance(q, dict):
            continue
        out.append({
            "name": str(q.get("name") or "").strip(),
            "type": str(q.get("quest_def") or "").strip(),
            "state": str(q.get("state") or "").strip(),
            "hours_left": q.get("expiry_hours"),
            "reward": q.get("reward") or [],
            "description": " ".join(COLOR.sub("", str(q.get("description") or "")).split())[:600],
        })
    return out


def show() -> str:
    """One line per quest, for the screen."""
    return "\n".join(f"- {q['name']} [{q['type']}] {q['state']}" for q in active()) or "no active quests"


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print(show())