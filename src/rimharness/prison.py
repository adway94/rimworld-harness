"""Prison and hospital beds, capturing the fallen and bringing prisoners into the colony.

The mod cannot set a bed for prisoners or patients, nor choose what to do with a prisoner, and does not tell who is down. The
saved game has it all. So between turns, with the game paused, the harness saves a passing copy, reads it, writes there what a
player would click and loads it, which takes a few seconds and only happens when there is something to set. The rest is the
game's own work: wardens carry, feed and recruit, with its odds and its times.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any

import httpx

from rimharness import control, engine, games, layout, letters, memory, places, watch
from rimharness.layout import Cell

logger = logging.getLogger("rimharness")
REACH = 2.5  # cells
JAILS = ("PrisonCell", "PrisonBarracks")
MODES = {"recruit": "AttemptRecruit", "release": "Release", "keep": "MaintainOnly"}
DOING = {"AttemptRecruit": "being invited to join", "Release": "about to be let go", "MaintainOnly": "only held"}
BED = re.compile(r'^(\t+)<thing Class="Building_Bed">\r?\n.*?^\1</thing>', re.M | re.S)
PERSON = re.compile(r'^(\t+)<thing Class="Pawn">\r?\n\t+<def>Human</def>.*?^\1</thing>', re.M | re.S)

_fallen: dict[int, dict[str, Any]] = memory.keep({}, "prison._fallen")  # on the ground and not ours: name, at
_held: dict[int, dict[str, Any]] = memory.keep({}, "prison._held")  # prisoners: name, at, resistance, loyal, mode
_cells: dict[str, int] = memory.keep({}, "prison._cells")  # prison rooms: beds
_coming: list[str] = memory.keep([], "prison._coming")  # prison rooms whose beds are ordered, not built
_asked: dict[int, str] = memory.keep({}, "prison._asked")  # what to do with each prisoner, not set in the game yet
_tasks: dict[int, dict[str, Any]] = memory.keep({}, "prison._tasks")  # who goes to capture each fallen one
_set: set[tuple[str, Cell]] = memory.keep(set(), "prison._set")
_quiet: list[int] = memory.keep([0], "prison._quiet")  # turns since the last passing copy: the letters pile up meanwhile
TIDY = 10  # turns: then a copy is made only to take the old letters off the screen  # beds already seen with the use of their room


# ---------------------------------------------------------------- the saved game

def _field(block: str, name: str) -> str:
    found = re.search(rf"<{name}>([^<]*)</{name}>", block)
    return found[1] if found else ""


def _beds(text: str, uses: dict[Cell, str]) -> str:
    """Set the beds of the prisons and hospitals, and take the mark off those of a room with another use now."""
    def one(found: re.Match[str]) -> str:
        bed = re.sub(r"\s*<(forOwnerType>Prisoner</forOwnerType|medical>True</medical)>", "", found[0])
        place = re.match(r"\((-?\d+), -?\d+, (-?\d+)\)", _field(bed, "pos"))
        use = uses.get((int(place[1]), int(place[2]))) if place else None
        if use is None:
            return found[0]
        mark = ("<forOwnerType>Prisoner</forOwnerType>" if use in JAILS else "<medical>True</medical>" if use == "Hospital" else "")
        if not mark or mark in found[0]:
            return bed if not mark else found[0]
        end = bed.rindex("</thing>")
        return f"{bed[:end]}\t{mark}\n{found[1]}{bed[end:]}"

    return BED.sub(one, text)


def _people(text: str, names: dict[int, dict[str, Any]]) -> str:
    """Note who is down and who is a prisoner, and set what was asked for them."""
    def one(found: re.Match[str]) -> str:
        person, deep = found[0], len(found[1])
        i = int(re.sub(r"\D", "", _field(person, "id")) or 0)
        guest = re.search(rf"^\t{{{deep + 1}}}<guest>.*?^\t{{{deep + 1}}}</guest>", person, re.M | re.S)
        if i not in names:
            return person
        if guest and _field(guest[0], "guestStatus") == "Prisoner":
            mode, loyal = _field(guest[0], "interactionMode"), _field(guest[0], "recruitable") == "False"
            wanted = MODES.get(_asked.pop(i, ""), mode)
            if loyal and wanted == MODES["recruit"]:
                wanted = mode
            _held[i] = {**names[i], "resistance": float(_field(guest[0], "resistance") or 0), "loyal": loyal, "mode": wanted}
            return person.replace(guest[0], guest[0].replace(f"<interactionMode>{mode}<", f"<interactionMode>{wanted}<"))
        if re.search(rf"^\t{{{deep + 2}}}<healthState>Down<", person, re.M):
            _fallen[i] = names[i]
        return person

    return PERSON.sub(one, text)


def _look() -> None:
    ours = {int(c["id"]) for c in engine.game("GET", "/api/v1/colonists", 10) or []}
    animals = {int(a["id"]) for a in engine.game("GET", "/api/v1/map/animals?map_id=0", 20) or []}
    others = {int(p["id"]): {"name": str(p.get("name")), "at": watch._at(p), "health": float(p.get("health", 1))}
              for p in engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or [] if int(p["id"]) not in ours | animals}
    _fallen.clear()
    _held.clear()
    _cells.clear()
    _coming.clear()
    uses: dict[Cell, str] = {}
    marks = set()
    for r in layout._seen["rooms"]:
        use = next((layout._uses[c] for c in r["cells"] if c in layout._uses), "")
        beds = {c for c in r["cells"] if places.BED.search(layout._built.get(c, ""))}
        if use in JAILS and any(places.BED.search(layout._plans.get(c, "")) for c in r["cells"]):
            _coming.append(r["name"])
        if use and beds and not r["missing"]:
            uses |= dict.fromkeys(r["cells"], use)
            marks |= {(use, c) for c in beds}
            if use in JAILS:
                _cells[r["name"]] = len(beds) // 2
    _quiet[0] += 1
    if not others and marks <= _set and (_quiet[0] < TIDY or letters.live()):
        return
    _quiet[0] = 0
    text = games.peek()
    if uses and not BED.search(text):
        games.odd("mark the beds of prisons and hospitals")
    if others and not PERSON.search(text):
        games.odd("see who is down or a prisoner, nor set what to do with a prisoner")
    changed = games.tidy_letters(_people(_beds(text, uses), others))
    if changed != text and games.reload(changed):
        control.report("beds_set")
    _set.clear()
    _set.update(marks)
    for i in _held:  # no longer an enemy to fight
        watch._attackers.pop(i, None)


async def survey() -> None:
    """Look at the fallen and the prisoners, and set beds and orders. The game is paused."""
    try:
        await asyncio.to_thread(_look)
    except (httpx.HTTPError, engine.Problem, OSError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("could not look after the prison", exc_info=True)


# ---------------------------------------------------------------- what the agents see

def text() -> str:
    """The fallen, the cells and the prisoners, with what can be done about them."""
    free = sum(_cells.values()) - len(_held)
    talkers = sorted(watch._people, key=lambda p: -int(p["skills"].get("social") or 0))[:3]
    wardens = ", ".join(f"{p['name']} {p['skills'].get('social') or 0}" for p in talkers)
    p = []
    if _fallen:
        p.append("FALLEN ON THE GROUND, not ours. They can be captured before they bleed out or get up:\n" + "\n".join(
            f"- {f['name']} (target {i}) at x={f['at'][0]},z={f['at'][1]}, health {f['health']:.0%}" for i, f in _fallen.items())
            + (f"\nThere is room for {free} in {', '.join(_cells)}: order capture." if free > 0 else f"\n{_no_bed().capitalize()}."))
    if _held:
        p.append("PRISONERS:\n" + "\n".join(
            f"- {h['name']} (target {i}), health {h['health']:.0%}, {DOING.get(h['mode'], h['mode'])}: " + (
                "loyal to their own people, will never join; the order prisoner can let them go" if h["loyal"] else
                f"resistance {h['resistance']:.1f}, joins soon after it reaches 0") for i, h in _held.items())
            + f"\nSomebody with the work Warden feeds them and talks to them; nobody else does. Best Social: {wardens or 'nobody'}.")
    elif _cells and not _fallen:
        p.append(f"PRISON READY: {free} free beds in {', '.join(_cells)}, for enemies that fall in a fight.")
    if _tasks:
        p.append("GOING TO CAPTURE: " + ", ".join(f"{t['name']} after {t['target']}" for t in _tasks.values()) + ".")
    return "\n".join(p)


# ---------------------------------------------------------------- orders

def _target(params: dict[str, Any], among: dict[int, dict[str, Any]], what: str) -> int:
    wanted = str(params.get("target") or params.get("target_thing_id") or params.get("target_id") or "").strip()
    found = next((i for i, x in among.items() if wanted and wanted.lower() in (str(i), x["name"].lower())), None)
    if found is None:
        raise ValueError(f"{wanted or 'nobody'} is not {what}. There are: "
                         + (", ".join(f"{x['name']} {i}" for i, x in among.items()) or "none"))
    return found


def _no_bed() -> str:
    if _coming:
        return (f"there is no free prison bed: the one of {', '.join(_coming)} is ordered and not built yet. A SleepingSpot costs "
                "nothing and is ready at once")
    return 'there is no free prison bed: furnish {"room": "A1", "as": "PrisonCell"} first, and wait until its bed is built'


def capture(params: dict[str, Any]) -> None:
    """Send a colonist to take a fallen person prisoner. A warden carries them to the cell."""
    i = _target(params, _fallen, "somebody down who can be captured")
    if sum(_cells.values()) <= len(_held) + len(_tasks.keys() - {i}):
        raise ValueError(_no_bed())
    who = int(params["colonist_id"])
    _tasks[i] = {"who": who, "target": _fallen[i]["name"], "at": _fallen[i]["at"],
                 "name": next((p["name"] for p in watch._people if p["id"] == who), str(who))}


def prisoner(params: dict[str, Any]) -> None:
    """Choose what to do with a prisoner; it is set at the start of the next turn."""
    i, do = _target(params, _held, "a prisoner"), str(params.get("do") or "recruit").lower()
    if do not in MODES:
        raise ValueError(f"a prisoner can be: {', '.join(MODES)}")
    if do == "recruit" and _held[i]["loyal"]:
        raise ValueError(f"{_held[i]['name']} is loyal to their own people and will never join: release or keep them")
    _asked[i] = do


def step() -> None:
    """Move every capture forward. Called over and over while the game runs."""
    if _tasks and not watch._standing():  # a fight comes first
        try:
            _step()
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            logger.warning("could not go on capturing", exc_info=True)


def _step() -> None:
    there = {int(p["id"]): watch._at(p) for p in engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or []}
    for i, t in list(_tasks.items()):
        if t["who"] not in there or math.dist(there.get(i, (-999, -999)), t["at"]) > 1:
            del _tasks[i]  # they died, got up or somebody carries them
            continue
        far = math.dist(there[t["who"]], t["at"])
        if far <= REACH:
            engine.game("POST", "/api/v1/pawn/edit/faction", 10, {"pawn_id": i, "make_prisoner": True})
            _asked[i] = "recruit"
            watch._attackers.pop(i, None)
            del _tasks[i]
            control.report("captured", who=t["name"], what=t["target"])
        elif far >= t.get("far", 0):  # not getting closer: they have not started or were called away
            watch._job(t["who"], "Goto", at=t["at"])
        t["far"] = far
