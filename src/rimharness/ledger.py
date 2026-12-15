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
from typing import Any

from rimharness import DATA, engine, memory, prison, stock, watch

logger = logging.getLogger("rimharness")
FOLDER = DATA / "ledger"
_last: dict[str, int] = memory.keep({}, "ledger._last")  # game -> tick of its last line written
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
        prisoners=list(prison._held.values()))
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


def read(game: str) -> list[dict[str, Any]]:
    """The game's turns, oldest first."""
    p = path(game)
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
