"""Prison and hospital beds, capturing the fallen and bringing prisoners into the colony.

A recent RIMAPI says who is down and who is a prisoner, sets beds and prisoners as the player's buttons do, and gives the
game's own Capture job. An older one cannot: the saved game has it all, so between turns, with the game paused, the harness
saves a passing copy, reads it, writes there what a player would click and loads it, which takes a few seconds and only
happens when there is something to set. The rest is the game's own work: wardens carry, feed and recruit, with its odds and
its times.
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
BEDS, MODE, CAPTURE = "/api/v1/things/bed", "/api/v1/pawn/prisoner/interaction", "/api/v1/pawn/capture"  # a recent RIMAPI
TRIES = 3  # capture orders the game cancels before the harness stops asking and says why
_beds_set: dict[int, list[Any]] = memory.keep({}, "prison._beds_set")  # bed: [owner type, medical] set through the mod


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


def live() -> bool:
    """Whether the mod does it all, without passing copies."""
    return engine.offers(BEDS) and engine.offers(MODE) and engine.offers(CAPTURE)


def _look_live(uses: dict[Cell, str]) -> None:
    for p in engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or []:
        if p.get("is_colonist") or p.get("is_animal") or watch._at(p)[0] < 0:
            continue  # off the map: in a pod still falling, a casket or a caravan
        i, who = int(p["id"]), {"name": str(p.get("name")), "at": watch._at(p), "health": float(p.get("health", 1))}
        if held := p.get("prisoner"):
            mode, loyal = str(held.get("interaction_mode") or ""), held.get("recruitable") is False
            wanted = MODES.get(_asked.pop(i, ""), mode)
            if loyal and wanted == MODES["recruit"]:
                wanted = mode
            if wanted != mode:
                engine.game("POST", MODE, 10, {"pawn_id": i, "mode": wanted})
            _held[i] = {**who, "resistance": float(held.get("resistance") or 0), "loyal": loyal, "mode": wanted}
        elif p.get("is_downed"):
            down = p.get("fallen") or {}
            _fallen[i] = {**who, "bleed_out": down.get("bleed_out_hours"),
                          "resist": (down["resistance_min"], down["resistance_max"]) if down.get("resistance_max") is not None else None}
    for b in engine.game("GET", "/api/v1/map/buildings?map_id=0", 20) or []:
        kind = str(b.get("def_name") or b.get("def") or "")
        if not places.BED.search(kind) or "position" not in b:
            continue
        at = watch._at(b)
        use = uses.get(at, "")
        want = ["Prisoner", False] if use in JAILS else ["Colonist", use == "Hospital"]
        if want != _beds_set.get(int(b["id"]), ["Colonist", False]):
            try:
                # the game sets a whole room at once, as its button does: a cell only counts if all its beds are for prisoners
                engine.game("POST", BEDS, 10, {"building_id": int(b["id"]), "owner_type": want[0], "medical": want[1]})
                _beds_set[int(b["id"])] = want
                control.report("beds_set")
            except httpx.HTTPStatusError as e:
                games.odd(f"set the bed at {at}: {engine.reason(e)}")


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
    if live():
        _look_live(uses)
        for i in _held:  # no longer an enemy to fight
            watch._attackers.pop(i, None)
        return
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


PASSION = {1: " (passion)", 2: " (burning passion)"}


def _profiles() -> None:
    """What each fallen person is good at, their traits and how fast they bleed: what capturing them would bring."""
    for i, f in _fallen.items():
        try:
            d = engine.game("GET", f"/api/v1/pawns/details?id={i}", 10) or {}
        except (httpx.HTTPError, ValueError):
            continue
        skills = (d.get("work_info") or {}).get("skills") or []
        best = sorted((s for s in skills if not s.get("totally_disabled")), key=lambda s: -int(s.get("level") or 0))[:3]
        f["skills"] = ", ".join(f"{s['name']} {s['level']}{PASSION.get(int(s.get('passion') or 0), '')}" for s in best)
        f["unable"] = ", ".join(str(s["name"]) for s in skills if s.get("totally_disabled"))
        f["traits"] = ", ".join(str(x.get("label")) for x in (d.get("work_info") or {}).get("traits") or [] if x.get("label"))
        f["bleeding"] = sum(float(h.get("bleed_rate") or 0) for h in (d.get("medical_info") or {}).get("hediffs") or [])


async def survey() -> None:
    """Look at the fallen and the prisoners, and set beds and orders. The game is paused."""
    try:
        await asyncio.to_thread(_look)
        await asyncio.to_thread(_profiles)
    except (httpx.HTTPError, engine.Problem, OSError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("could not look after the prison", exc_info=True)


# ---------------------------------------------------------------- what the agents see

def _fallen_line(i: int, f: dict[str, Any]) -> str:
    bleed = (f"bleeds to death in {f['bleed_out']:.1f} hours" if f.get("bleed_out") is not None
             else f"bleeding {f['bleeding']:.0%} of their blood a day" if f.get("bleeding") else "not bleeding")
    return (f"- {f['name']} (target {i}) at x={f['at'][0]},z={f['at'][1]}, health {f['health']:.0%}, {bleed}"
            + (f"; best at {f['skills']}" if f.get("skills") else "") + (f"; never does {f['unable']}" if f.get("unable") else "")
            + (f"; traits: {f['traits']}" if f.get("traits") else "")
            + (f"; as a prisoner their resistance would be {f['resist'][0]:.0f} to {f['resist'][1]:.0f}" if f.get("resist") else ""))


def text() -> str:
    """The fallen, the cells and the prisoners, with what can be done about them."""
    free = sum(_cells.values()) - len(_held)
    talkers = sorted(watch._people, key=lambda p: -int(p["skills"].get("social") or 0))[:3]
    wardens = ", ".join(f"{p['name']} {p['skills'].get('social') or 0}" for p in talkers)
    p = []
    if _fallen:
        p.append("FALLEN ON THE GROUND, not ours. They can be captured before they bleed out or get up; each prisoner takes a "
                 "prison bed and the wardens' time, and the rest can be left where they are:\n"
                 + "\n".join(_fallen_line(i, f) for i, f in _fallen.items())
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
        return f"there is no free prison bed: the one of {', '.join(_coming)} is ordered and not built yet"
    return 'there is no free prison bed: furnish {"room": "A1", "as": "PrisonCell"} first, and wait until its bed is built'


def capture(params: dict[str, Any]) -> None:
    """Send a colonist to take a fallen person prisoner. A warden carries them to the cell."""
    i = _target(params, _fallen, "somebody down who can be captured")
    if sum(_cells.values()) <= len(_held) + len(_tasks.keys() - {i}):
        raise ValueError(_no_bed())
    who = int(params["colonist_id"])
    task = {"who": who, "target": _fallen[i]["name"], "at": _fallen[i]["at"],
            "name": next((p["name"] for p in watch._people if p["id"] == who), str(who))}
    if live():
        _carry(i, task)
    _tasks[i] = task


def _carry(i: int, t: dict[str, Any]) -> None:
    """The player's capture order: the game checks it, chooses the prison bed and the colonist carries them there."""
    t["tries"] = t.get("tries", 0) + 1
    try:
        said = engine.game("POST", CAPTURE, 10, {"pawn_id": t["who"], "target_pawn_id": i}) or {}
    except httpx.HTTPStatusError as e:
        raise ValueError(engine.reason(e)) from e
    t["bed"] = said.get("bed_id")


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
    pawns = {int(p["id"]): p for p in engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or []}
    there = {i: watch._at(p) for i, p in pawns.items()}
    for i, t in list(_tasks.items()):
        if live():
            _follow(i, t, pawns, there)
            continue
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


def _follow(i: int, t: dict[str, Any], pawns: dict[int, dict[str, Any]], there: dict[int, tuple[int, int]]) -> None:
    """Watch the game's Capture job until they lie in a prison bed."""
    if (pawns.get(i) or {}).get("prisoner"):
        _held[i] = {"name": t["target"], "at": there[i], "health": float(pawns[i].get("health", 1)), "resistance": 0.0,
                    "loyal": False, "mode": MODES["recruit"]}
        _asked[i] = "recruit"
        watch._attackers.pop(i, None)
        del _tasks[i]
        control.report("captured", who=t["name"], what=t["target"])
        return
    if t["who"] not in there or not (pawns.get(i) or {}).get("is_downed"):
        del _tasks[i]  # they died or got up
        return
    if _doing(t["who"]) != "Capture" and math.dist(there[i], t["at"]) <= 1:
        try:  # still where they fell and nobody on it: called away, or the game dropped the job
            if t.get("tries", 0) >= TRIES:
                raise ValueError(f"the game dropped the order {TRIES} times")
            _carry(i, t)
        except ValueError as e:
            del _tasks[i]
            games.odd(f"capture {t['target']}: {e}")


def _doing(who: int) -> str:
    return str(((engine.game("GET", f"/api/v1/colonist/detailed?id={who}", 10) or {}).get("colonist_work_info") or {})
               .get("current_job") or "")
