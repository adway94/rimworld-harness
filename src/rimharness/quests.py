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


GIVE = "/api/v1/pawn/give-items"


def visitors() -> str:
    """People of other factions on the map, so a quest's name can be matched to a number. Needs a recent RIMAPI."""
    if not engine.offers(GIVE):
        return ""
    try:
        pawns = engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or []
    except (httpx.HTTPError, ValueError):
        return ""
    them = [p for p in pawns if not (p.get("is_colonist") or p.get("is_animal") or p.get("is_hostile") or p.get("prisoner"))
            and p.get("faction")]
    return ("PEOPLE OF OTHER FACTIONS ON THE MAP: " + ", ".join(f"{p['name']} (target {p['id']}, {p['faction']})" for p in them[:15])
            + ".") if them else ""


def give(params: dict[str, Any]) -> None:
    """A colonist carries to a pawn who asks for items what they ask for, as the player's right click does."""
    if not engine.offers(GIVE):
        raise ValueError("this version of RIMAPI cannot hand items over: say in your summary what to give and to whom, and "
                         "the player hands it over")
    wanted = str(params.get("target") or params.get("target_thing_id") or "").strip()
    if not wanted.isdigit():
        raise ValueError("give needs the number of the person who asks, from PEOPLE OF OTHER FACTIONS ON THE MAP")
    body = {"pawn_id": int(params["colonist_id"]), "receiver_pawn_id": int(wanted)}
    if str(params.get("item") or "").isdigit():
        body["thing_id"] = int(params["item"])
    try:
        engine.game("POST", GIVE, 10, body)
    except httpx.HTTPStatusError as e:
        raise ValueError(engine.reason(e)) from e


def show() -> str:
    """One line per quest, for the screen."""
    return "\n".join(f"- {q['name']} [{q['type']}] {q['state']}" for q in active()) or "no active quests"


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print(show())