"""Everything the colony was, turn by turn, kept with the game across runs: the history that trends and forecasts read.

One line per turn in `data/ledger/<game>.jsonl`: the date, the weather, each colonist's health, mood and needs,
all the stock by kind, research, power, wealth, alerts, attackers and prisoners. The game is the save the run's progress
goes to; when that is a new copy, it starts with the history of the game it was copied from. A game loaded back to an
earlier moment rewrites its future: the lines after that moment go.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

import httpx
from typing import Any

from rimharness import DATA, engine, memory, prison, stock, watch

logger = logging.getLogger("rimharness")
FOLDER = DATA / "ledger"
_last: dict[str, int] = memory.keep({}, "ledger._last")  # game -> tick of its last line written
_climate: dict[str, Any] = memory.keep({}, "ledger._climate")  # the date and the year's temperatures, with a newer mod
CLIMATE = "/api/v1/map/climate"  # a newer RIMAPI
THREAT = "/api/v1/map/threat"  # the same: raid points and wealth
_threat: dict[str, Any] = memory.keep({}, "ledger._threat")
LEAVE_OUT = {"map": {"structures", "ore_deposits", "terrain"}, "research": {"available"}}  # big, and kept elsewhere


def path(game: str) -> Path:
    return FOLDER / (re.sub(r'[<>:"/\\|?*]', "_", game) + ".jsonl")


def record(state: Any, date: str | None) -> dict[str, Any]:
    """This turn, as one line: RLE's whole state but the map's bulk, plus what the harness counted itself."""
    line = state.model_dump(mode="json", exclude=LEAVE_OUT)
    line.update(
        tick=state.colony.tick, date=date,
        stock={"near": dict(stock._have), "far": dict(stock._away)},
        lying=[{k: v for k, v in g.items() if k != "ids"} | {"at": g["at"][:3]} for g in stock._lying],
        attackers=[{"def": a.get("def"), "name": a.get("name"), "at": a.get("at"), "did": a.get("did")} for _, a in watch._standing()],
        prisoners=list(prison._held.values()), climate=dict(_climate) or None, threat=dict(_threat) or None)
    return line


def _games() -> tuple[str, str]:
    """(the game played, the save its progress goes to), as the run wrote them; outside a run, the chosen game."""
    about: dict[str, Any] = {}
    if folder := os.environ.get("RIMHARNESS_RUN_DIR"):
        try:
            about = json.loads((Path(folder) / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    game = str(about.get("game") or engine.load_config().get("game") or "")
    return game, str(about.get("save") or game)


def write(state: Any, date: str | None) -> None:
    """Add this turn to the game's ledger. A failure is logged and the turn goes on."""
    for kept, route in ((_climate, CLIMATE), (_threat, THREAT)):
        kept.clear()
        if engine.offers(route):
            try:
                kept.update(engine.game("GET", route + "?map_id=0", 10) or {})
            except (httpx.HTTPError, ValueError):
                logger.warning("could not read %s", route, exc_info=True)
    source, game = _games()
    if not game:
        return
    try:
        line = record(state, date)
        p = path(game)
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists() and source != game and (before := read(source)):  # a copy carries on that game's history
            p.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in before), encoding="utf-8")
        if game not in _last or _last[game] >= line["tick"]:
            old = read(game)
            _last[game] = old[-1].get("tick", 0) if old else -1
        if _last[game] >= line["tick"]:  # loaded back: those turns did not happen
            p.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in old if x.get("tick", 0) < line["tick"]),
                         encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        _last[game] = line["tick"]
    except (OSError, ValueError, TypeError, AttributeError):
        logger.warning("could not write the ledger", exc_info=True)


def read(game: str | None) -> list[dict[str, Any]]:
    """The game's turns, oldest first; none when no game is chosen."""
    if not game:
        return []
    p = path(game)
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---------------------------------------------------------------- trends

TICKS_A_DAY = 60000
COLONY = {"food_days": "food_days", "wealth": "wealth", "mood": "mood_average", "population": "population"}
GROUPS = {"meals": ("Meal",), "raw food": stock.RAW, "medicine": ("Medicine",)}
WATCHED = ("food_days", "meals", "raw food", "medicine", "WoodLog", "Steel", "ComponentIndustrial")  # in the resources prompt
DAYS = 3  # the stretch a trend is measured over


def value(line: dict[str, Any], what: str) -> float | None:
    """One number of a turn: a colony figure, a group of items or one item by def name, near and far together."""
    w = what.strip()
    if w.lower() in ("threat", "threat_points", "raid points"):
        v = (line.get("threat") or {}).get("threat_points")
        return None if v is None else float(v)
    if w.lower() in COLONY:
        v = (line.get("colony") or {}).get(COLONY[w.lower()])
        return None if v is None else float(v)
    have = dict((line.get("stock") or {}).get("near") or {})
    for k, n in ((line.get("stock") or {}).get("far") or {}).items():
        have[k] = have.get(k, 0) + n
    if (prefix := GROUPS.get(w.lower())) is not None:
        return float(sum(n for k, n in have.items() if k.startswith(prefix)))
    name = next((k for k in have if k.lower() == w.lower()), None)
    return float(have[name]) if name else 0.0 if have else None


def _when(line: dict[str, Any]) -> str:
    """The game's own date, short: "Aprimay 14, 9h"."""
    date = re.match(r"(\d+)\w* of (\w+), \d+, (\d+)h", str(line.get("date") or ""))
    return f"{date.group(2)} {date.group(1)}, {date.group(3)}h" if date else f"tick {line.get('tick')}"


def trend(what: str, days: float = DAYS) -> str:
    """How a number went over the last days of this game, its change a day and, if falling, when it runs out."""
    lines = read(_games()[1])
    if not lines:
        return "No turns of this game are kept yet."
    now = lines[-1]["tick"]
    points = [(x["tick"], v) for x in lines if x["tick"] >= now - days * TICKS_A_DAY and (v := value(x, what)) is not None]
    known = what.strip().lower() in (*COLONY, "threat", "threat_points", "raid points") or what.strip().lower() in GROUPS or any(
        what.strip().lower() in (k.lower() for part in ("near", "far") for k in (x.get("stock") or {}).get(part) or {}) for x in lines)
    if not points or not known:
        return f"Nothing called {what!r} in the turns kept. Try food_days, wealth, mood, population, meals, raw food, medicine or a def name."
    when = {x["tick"]: _when(x) for x in lines}
    shown = points if len(points) <= 8 else [points[round(i * (len(points) - 1) / 7)] for i in range(8)]
    said = ", ".join(f"{when[t]}: {v:g}" for t, v in shown)
    span = (points[-1][0] - points[0][0]) / TICKS_A_DAY
    if len({v for _, v in points}) == 1:
        return f"{what}: steady at {points[0][1]:g} over the last {span:.1f} days."
    if len(points) < 2 or span < 0.25:
        return f"{what}: {said}. Too short a stretch for a trend."
    n = len(points)
    mt, mv = sum(t for t, _ in points) / n, sum(v for _, v in points) / n
    slope = sum((t - mt) * (v - mv) for t, v in points) / (sum((t - mt) ** 2 for t, _ in points) or 1) * TICKS_A_DAY
    last = points[-1][1]
    end = (f"; at that pace it runs out in about {last / -slope:.1f} days" if slope < 0 and last > 0 and what.lower() != "food_days"
           else "")
    return f"{what} over the last {span:.1f} days: {said}. Change: {slope:+.1f} a day{end}."


def trends() -> str:
    """The numbers resources watch, one line each, when there are days enough to see where they go."""
    lines = read(_games()[1])
    if len(lines) < 2 or (lines[-1]["tick"] - lines[0]["tick"]) < TICKS_A_DAY / 4:
        return ""
    return "TRENDS (from this game's own history; tools: trend for any other number):\n" + "\n".join(
        "- " + trend(w) for w in WATCHED)


def calendar() -> str:
    """Today, and when the growing season ends or starts and the cold comes, from the game's climate."""
    c = _climate
    twelfths = c.get("twelfths") or []
    if not twelfths or c.get("twelfth") not in [x["twelfth"] for x in twelfths]:
        return ""
    i = [x["twelfth"] for x in twelfths].index(c["twelfth"])
    left = 5 - (int(c.get("day", 1)) - 1) % 5  # days to the end of this twelfth, today included
    now = twelfths[i]
    change = next(((k, twelfths[(i + k) % 12]) for k in range(1, 12) if twelfths[(i + k) % 12]["growing"] != now["growing"]), None)
    if change is None:
        season = "Crops grow all year here." if now["growing"] else "Crops never grow outdoors here: the average is never 6 to 42 C."
    else:
        k, then = change
        days = left + 5 * (k - 1)
        season = (f"Crops grow now; the growing season ends in {days} days, when {then['quadrum']} {then['days']} averages "
                  f"{then['average_temperature']:.0f} C." if now["growing"] else
                  f"Crops do not grow now ({now['average_temperature']:.0f} C on average); they grow again in {days} days, "
                  f"from {then['quadrum']} {then['days']}.")
    cold, hot = min(twelfths, key=lambda x: x["average_temperature"]), max(twelfths, key=lambda x: x["average_temperature"])
    return (f"CALENDAR: today {c.get('quadrum')} {c.get('day')}, {c.get('season')}, {float(c.get('outdoor_temperature', 0)):.0f} C "
            f"outdoors. {season} Coldest: {cold['quadrum']} {cold['days']}, {cold['average_temperature']:.0f} C on average; "
            f"hottest: {hot['quadrum']} {hot['days']}, {hot['average_temperature']:.0f} C.")


def raids() -> str:
    """How big a raid would be now, as the storyteller counts it, and where the colony's wealth is going."""
    if not _threat.get("threat_points"):
        return ""
    lines = read(_games()[1])
    rising = trend("wealth") if len(lines) > 1 else ""
    return (f"RAID SIZE: a raid now would have about {float(_threat['threat_points']):.0f} points, as the storyteller counts them; "
            f"they grow with the colony's wealth ({float(_threat.get('wealth_total', 0)):.0f}: items "
            f"{float(_threat.get('wealth_items', 0)):.0f}, buildings {float(_threat.get('wealth_buildings', 0)):.0f}, people and "
            f"animals {float(_threat.get('wealth_pawns', 0)):.0f}). The tool trend with \"threat\" shows how they went."
            + (f" {rising}" if rising and "Too short" not in rising else ""))
