"""What the agents ask the chief for, kept until it is answered: a workbench, a building, somebody's work.

A note to the chief lasts one turn; a request stays open turn after turn, in `data/requests/<game>.sqlite`, until the
chief says it is done or refused. Only the open ones reach its prompt, at most `SHOWN`; the same thing asked twice is
one request with both askers; one nobody asked again nor the chief answered for `EXPIRE` ticks lapses. Like the ledger,
it goes with the save the run plays on, a copy starts with its source's requests, and loading back an earlier moment
takes away what was asked or answered after it.
"""

from __future__ import annotations

import difflib
import logging
import re
import shutil
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

from rimharness import DATA, knowledge, layout, ledger, memory, stock

logger = logging.getLogger("rimharness")
FOLDER = DATA / "requests"
SHOWN = 10  # open requests in the chief's prompt
EACH = 3  # requests one agent may make in a turn
EXPIRE = 3 * 60000  # ticks, three days, without being asked again nor answered
SAME = 0.75  # how alike two requests must read to be the same one
TICKS_A_DAY = 60000
_now: dict[str, int] = memory.keep({"tick": 0}, "requests._now")
STATES = {"done", "refused", "keep"}


def path(game: str) -> Path:
    return FOLDER / (re.sub(r'[<>:"/\\|?*]', "_", game) + ".sqlite")


def _open() -> sqlite3.Connection | None:
    source, game = ledger._games()
    if not game:
        return None
    p = path(game)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists() and source != game and path(source).exists():  # a copy carries on what its game asked
        shutil.copy2(path(source), p)
    con = sqlite3.connect(p)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY, who TEXT, what TEXT, why TEXT, made INTEGER, "
                "seen INTEGER, reviewed INTEGER, answer TEXT, status TEXT DEFAULT 'open', closed INTEGER)")
    return con


def _db() -> Any:
    """The game's requests, closed after use; None outside a game."""
    con = _open()
    return closing(con) if con is not None else nullcontext(None)


def _day(tick: int) -> str:
    return f"day {tick // TICKS_A_DAY + 1}"


def turn(tick: int) -> None:
    """A new turn at this moment of the game: undo what came after it if loaded back, and let the forgotten lapse."""
    _now["tick"] = tick
    try:
        with _db() as con:
            if con is None:
                return
            with con:
                con.execute("DELETE FROM requests WHERE made > ?", (tick,))
                con.execute("UPDATE requests SET status='open', closed=NULL WHERE closed > ?", (tick,))
                con.execute("UPDATE requests SET reviewed=NULL, answer=NULL WHERE reviewed > ?", (tick,))
                con.execute("UPDATE requests SET seen=made WHERE seen > ?", (tick,))
                con.execute("UPDATE requests SET status='expired', closed=? WHERE status='open' AND "
                            "MAX(seen, COALESCE(reviewed, 0)) < ?", (tick, tick - EXPIRE))
    except (sqlite3.Error, OSError):
        logger.warning("could not read the requests", exc_info=True)


def ask(role: str, items: Any) -> None:
    """Keep what an agent asks the chief for; the same thing already open gets one more asker instead."""
    if isinstance(items, (str, dict)):
        items = [items]
    if not isinstance(items, list):
        return
    tick = _now["tick"]
    try:
        with _db() as con:
            if con is None:
                return
            with con:
                for item in items[:EACH]:
                    what = str((item.get("what") if isinstance(item, dict) else item) or "").strip()[:200]
                    why = str(item.get("why") or "").strip()[:200] if isinstance(item, dict) else ""
                    if not what:
                        continue
                    same = next((r for r in con.execute("SELECT * FROM requests WHERE status='open'")
                                 if difflib.SequenceMatcher(None, r["what"].lower(), what.lower()).ratio() >= SAME), None)
                    if same:
                        who = same["who"] if role in same["who"].split(", ") else f"{same['who']}, {role}"
                        con.execute("UPDATE requests SET who=?, why=?, seen=? WHERE id=?",
                                    (who, why or same["why"], tick, same["id"]))
                    else:
                        con.execute("INSERT INTO requests (who, what, why, made, seen) VALUES (?, ?, ?, ?, ?)",
                                    (role, what, why, tick, tick))
    except (sqlite3.Error, OSError):
        logger.warning("could not keep a request", exc_info=True)


def answer(items: Any) -> None:
    """The chief's word on open requests: done or refused closes them, keep says it is on its way."""
    if not isinstance(items, list):
        return
    tick = _now["tick"]
    try:
        with _db() as con:
            if con is None:
                return
            with con:
                for item in items:
                    if not isinstance(item, dict) or not str(item.get("id", "")).isdigit():
                        continue
                    status = str(item.get("status") or "keep").lower()
                    status = status if status in STATES else "keep"
                    said = str(item.get("answer") or "").strip()[:200]
                    con.execute("UPDATE requests SET reviewed=?, answer=?, status=?, closed=? WHERE id=? AND status='open'",
                                (tick, said, "open" if status == "keep" else status, None if status == "keep" else tick,
                                 int(item["id"])))
    except (sqlite3.Error, OSError):
        logger.warning("could not keep the chief's answer", exc_info=True)


def _rows(sql: str, *args: Any) -> list[sqlite3.Row]:
    try:
        with _db() as con:
            return [] if con is None else list(con.execute(sql, args))
    except (sqlite3.Error, OSError):
        logger.warning("could not read the requests", exc_info=True)
        return []


def text() -> str:
    """The open requests, for the chief: the ones it answered least lately first."""
    rows = _rows("SELECT * FROM requests WHERE status='open' ORDER BY COALESCE(reviewed, 0), made")
    if not rows:
        return ""
    lines = [f"- #{r['id']} {r['who']}, since {_day(r['made'])}: {r['what']}" + (f" (why: {r['why']})" if r["why"] else "")
             + (f". You said on {_day(r['reviewed'])}: {r['answer']}" if r["reviewed"] is not None and r["answer"] else "")
             for r in rows[:SHOWN]]
    if len(rows) > SHOWN:
        lines.append(f"- and {len(rows) - SHOWN} more, older answered")
    return ("OPEN REQUESTS FROM THE AGENTS (they stay until you close them; answer each you decide on in \"requests\": done "
            "when it is built or given, refused with why, keep when it is on its way; one unanswered and not asked again for "
            f"{EXPIRE // TICKS_A_DAY} days lapses):\n" + "\n".join(lines))


def for_agent(role: str) -> str:
    """What this agent asked and what became of it: the open ones, and those closed in the last day."""
    since = _now["tick"] - TICKS_A_DAY
    rows = [r for r in _rows("SELECT * FROM requests WHERE status='open' OR closed >= ? ORDER BY made", since)
            if role in r["who"].split(", ")]
    if not rows:
        return ""
    return "YOUR REQUESTS TO THE CHIEF (do not ask again what is open):\n" + "\n".join(
        f"- #{r['id']} {r['what']}: " + {"open": "open", "done": "done", "refused": "refused", "expired": "lapsed"}[r["status"]]
        + (f", the chief said: {r['answer']}" if r["answer"] else "") for r in rows)


HOW = ('To ask the chief for something that is not yours to do (a workbench, a building, work for a colonist), add a '
       'top-level key "requests": [{"what": "<one thing>", "why": "<what it is for>"}] (max 3). It stays open turn after turn '
       "until the chief closes it.")


FOR = {  # what makes a workbench one an agent's work needs: a test on each thing it makes, (def name, kind, facts)
    "resource_manager": lambda d, k, f: "nutrition" in f or d.startswith("Butcher") or k == "Apparel" and "armor_sharp" not in f,
    "medical_officer": lambda d, k, f: "medical_potency" in f,
    "defense_commander": lambda d, k, f: (k == "Weapon" or "armor_sharp" in f) and not d.startswith("Mech_"),
    "construction_planner": lambda d, k, f: d.startswith(("Blocks", "Make_StoneBlocks", "ComponentIndustrial")),
}
BENCHES = 6  # workbenches shown to one agent


def benches(role: str) -> str:
    """The workbenches this agent's work needs, from the game's data: which stand, and what the others make and cost."""
    if not (wants := FOR.get(role)):
        return ""
    built = {line[2:].split(":", 1)[0] for line in stock._benches}
    done = layout._researched[0] if layout._researched else set()
    found = []
    for d, facts in knowledge.benches():
        makes = facts.split("; makes ", 1)[1].split(", ")
        about = knowledge.kinds(makes)
        mine = [m for m in makes if wants(m, *about.get(m, ("", "")))]
        if mine:
            need = [r.strip() for r in facts.split("requires research ", 1)[1].split(";", 1)[0].split(",")] if "requires research " in facts else []
            missing = [r for r in need if r not in done]
            cost = facts.split("; cost ", 1)[1].split(";", 1)[0] if "; cost " in facts else "?"
            found.append((d in built, len(missing), len(mine), d, mine, cost, missing))
    if not found:
        return ""
    found.sort(key=lambda x: (not x[0], x[1], -x[2]))
    lines = [f"- {d}: " + ("BUILT. " if b else "") + f"makes {', '.join(mine[:6])}" + (" and more" if len(mine) > 6 else "")
             + ("" if b else f"; cost {cost}" + (f"; needs research {', '.join(missing)} first" if missing else "; can be built now"))
             for b, _, _, d, mine, cost, missing in found[:BENCHES]]
    return ("WORKBENCHES FOR YOUR WORK (from the game's data; ask the chief with requests for one you need, and why):\n"
            + "\n".join(lines))
