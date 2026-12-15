"""Winning over animals and wild people, with the odds of the game.

A recent RIMAPI marks an animal to be tamed as the player's tool does, and the game does the rest: whoever has the work
Handling and the skill goes, offers food and tries every 12 hours. An older one cannot mark it, and without the mark the game
drops the job. Then the harness does what a handler does: while the game runs, it sends the colonist after the animal and
makes one attempt once they are close. The game rolls the dice with their skill and the wildness of the animal. The two limits
that the game puts on its own job are kept here: the skill each animal asks for, and one attempt every 12 hours. Only the food
the handler would offer is not spent.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any

import httpx

from rimharness import control, engine, knowledge, memory, watch

logger = logging.getLogger("rimharness")
AGAIN = 30_000  # ticks between two attempts on the same animal: TameUtility.MinTameInterval in the game
REACH = 5  # cells; the game lets two creatures interact from 6
TIRED = 15_000  # ticks after an animal that cannot be reached before letting the colonist go back to work
NEAR = 70  # cells from our people: farther ones are not worth the walk
BUSY = ("LayDown", "Ingest", "Wait_Combat", "AttackMelee", "AttackStatic", "Wear", "Equip")  # what is not interrupted
WILD = "Wild person"

_tasks: dict[int, dict[str, Any]] = memory.keep({}, "taming._tasks")  # target: who, name, kind, tries, next, since (following, or 0)
_around: dict[int, dict[str, Any]] = memory.keep({}, "taming._around")  # every animal and wild person that is not ours: kind, at
_ours: dict[str, int] = memory.keep({}, "taming._ours")
_handlers: list[dict[str, Any]] = memory.keep([], "taming._handlers")
_facts: dict[str, tuple[float, str]] = memory.keep({}, "taming._facts")  # kind: (wildness, what is worth knowing)


def least_skill(wildness: float) -> int:
    """The Animals skill that the game asks for, from 0 to 1 of wildness."""
    if wildness < 0.15:
        return 0
    return round(1 + 9 * (wildness - 0.15) / 0.83 if wildness <= 0.98 else 10 + 400 * (min(wildness, 0.99) - 0.98))


def _known(kind: str) -> tuple[float, str]:
    if kind == WILD:
        return 0.75, "joins as one more colonist"
    if kind not in _facts:
        line = next(iter(knowledge.facts([kind])), "")
        wild = re.search(r"wildness ([\d.]+)%", line)
        _facts[kind] = (float(wild[1]) / 100 if wild else 0.0, "; ".join(
            x for x in line.split("; ") if x.startswith(("gives ", "needs a pen", "hunts", "carries"))))
    return _facts[kind]


def _needs(kind: str) -> int:
    return 7 if kind == WILD else least_skill(_known(kind)[0])


def _look(tick: int) -> None:
    animals = engine.game("GET", "/api/v1/map/animals?map_id=0", 20) or []
    _around.clear()
    _ours.clear()
    for a in animals:
        if a.get("faction"):
            _ours[a["def"]] = _ours.get(a["def"], 0) + (a["faction"] == "PlayerColony")
        else:  # older versions of the mod give z as y
            at = a["position"]
            _around[int(a["id"])] = {"kind": str(a["def"]), "at": (int(at["x"]), int(at.get("z") or at.get("y") or 0))}
    _handlers[:] = sorted(({"id": p["id"], "name": p["name"], "at": p["at"], "skill": int(p["skills"].get("animals") or 0)}
                           for p in watch._people), key=lambda p: -p["skill"])
    if watch.strangers:
        came = engine.game("GET", "/api/v1/incidents?map_id=0", 10) or {}
        when = [tick - float(i["days_since_occurred"]) * 60_000 for i in (came.get("incidents") or [])
                if i.get("incident_def") == "WildManWandersIn"]
        # the list of incidents works in any language, and the title when the incident did not come by itself
        wild = {name for name, (at, title) in watch.strangers.items()
                if any(abs(at - t) < 2500 for t in when) or re.search(r"\bwild (wo)?man\b", title, re.I)}
        known = {h["id"] for h in _handlers}
        for p in engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or [] if wild else []:
            if p["name"] in wild and int(p["id"]) not in known:
                _around[int(p["id"])] = {"kind": WILD, "at": watch._at(p), "name": p["name"]}


async def survey(tick: int) -> None:
    try:
        await asyncio.to_thread(_look, tick)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("could not look at the animals", exc_info=True)


def text(full: bool = True) -> str:
    """What could be won over and who can do it. The short version is for the chief."""
    best = _handlers[0]["skill"] if _handlers else 0
    groups: dict[str, list[tuple[float, int]]] = {}
    for i, a in _around.items():
        far = min((math.dist(a["at"], h["at"]) for h in _handlers), default=999)
        if far <= NEAR or a["kind"] == WILD:
            groups.setdefault(a["kind"], []).append((far, i))
    can = sorted((k for k in groups if _needs(k) <= best), key=lambda k: (k != WILD, _needs(k)))
    useful = [k for k in can if re.search("joins|gives|carries", _known(k)[1])]
    lines = []
    for kind in useful[:8]:
        far, i = min(groups[kind])
        wild, worth = _known(kind)
        name = f"{kind} {_around[i]['name']}" if kind == WILD else f"{kind} x{len(groups[kind])}"
        lines.append(f"- {name}: " + (f"target {i}, {far:.0f} cells away, " if full else "")
                     + f"wildness {wild:.0%}, asks for Animals {_needs(kind)}" + (f"; {worth}" if worth else ""))
    parts = []
    if full and (rest := [f"{k} {min(groups[k])[1]}" for k in can if k not in useful]):
        lines.append(f"- others, that only eat or keep company: {', '.join(rest[:8])}")
    if lines:
        parts.append("COULD BE TAMED instead of hunted:\n" + "\n".join(lines))
        parts.append("WHO CAN: " + ", ".join(f"{h['name']} (id {h['id']}) Animals {h['skill']}" for h in _handlers) + "."
                     + (" The wilder it is and the less skill they have, the more attempts it takes; the game allows one every 12 "
                        "hours for each animal. Order tame once: it goes on by itself until it works."
                        + (" The animal is marked as the game's tool does: whoever has the work Handling and the skill goes, so "
                           "give Handling to a good handler." if marks() else "") if full else
                        " resource_manager orders it with tame."))
    if going := [f"{t['name']} after {t['kind']} {i}, {t['tries']} attempts so far" for i, t in _tasks.items()]:
        parts.append("BEING TAMED: " + "; ".join(going) + ".")
    if mine := [f"{n} {k}" for k, n in _ours.items() if n]:
        parts.append("OUR ANIMALS: " + ", ".join(mine) + ".")
    return "\n".join(parts)


def tame(params: dict[str, Any]) -> None:
    """Have a colonist win over one animal or wild person, for as many turns as it takes."""
    wanted = str(params.get("target") or params.get("target_thing_id") or "").strip()
    if not _around:
        _look(0)
    if not wanted.isdigit() or int(wanted) not in _around:
        raise ValueError(f"tame needs the number of a wild animal of the map; {wanted or 'nothing'} is not one")
    i, who = int(wanted), next((h for h in _handlers if h["id"] == int(params["colonist_id"])), None)
    if who is None:
        raise ValueError("nobody of the colony has that number")
    kind = _around[i]["kind"]
    if who["skill"] < _needs(kind):
        raise ValueError(f"{kind} asks for Animals {_needs(kind)} and {who['name']} has {who['skill']}; the best is "
                         f"{_handlers[0]['name']} with {_handlers[0]['skill']}")
    old = _tasks.get(i, {})
    marked = kind != WILD and _mark(i)
    _tasks[i] = {"who": who["id"], "name": who["name"], "kind": kind, "tries": old.get("tries", 0), "next": old.get("next", 0), "since": 0,
                 "marked": marked}


def marks() -> bool:
    """Whether the mod marks animals to tame. Older versions answer yes to a type they do not know and mark nothing, so the
    version is told by the other routes that came with it."""
    return engine.offers("/api/v1/pawn/give-items")


def _mark(i: int) -> bool:
    """Mark the animal as the player's tame tool does. False when this version of the mod cannot."""
    if not marks():
        return False
    x, z = _around[i]["at"]
    try:
        said = engine.game_full("POST", "/api/v1/order/designate/area", 10, {
            "map_id": 0, "type": "tame", "point_a": {"x": x, "y": 0, "z": z}, "point_b": {"x": x, "y": 0, "z": z}})
    except httpx.HTTPStatusError as e:
        raise ValueError(engine.reason(e)) from e
    if warnings := said.get("warnings"):
        raise ValueError("; ".join(map(str, warnings)))
    return True


def step() -> None:
    """Move every attempt forward a little. Called over and over while the game runs."""
    if _tasks:
        try:
            _step()
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            logger.warning("could not go on taming", exc_info=True)


def _step() -> None:
    tick = int(engine.game("GET", "/api/v1/game/state", 10)["game_tick"])
    animals = {int(a["id"]): a for a in engine.game("GET", "/api/v1/map/animals?map_id=0", 20) or []}
    places = {int(p["id"]): watch._at(p) for p in engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or []}
    people = {int(c["id"]) for c in engine.game("GET", "/api/v1/colonists", 10) or []}
    busy = set()
    for i, t in sorted(_tasks.items(), key=lambda x: not x[1]["since"]):  # who already follows one goes on with it
        who = t["who"]
        if i in people or (animals.get(i) or {}).get("faction") == "PlayerColony":
            _end(i, t, places)
            control.report("tamed", who=t["name"], what=t["kind"], tries=t["tries"])
        elif i not in places or who not in people:
            _end(i, t, places)
        elif t.get("marked"):
            continue  # the game's own handlers do it
        elif watch._standing():  # a fight comes first
            t["since"] = 0
        elif who not in busy and tick >= t["next"]:
            busy.add(who)
            if math.dist(places[who], places[i]) <= REACH and t["since"]:
                try:
                    engine.game("POST", "/api/v1/pawns/interactions/force", 10, {
                        "initiator_id": who, "recipient_id": i, "interaction_def_name": "TameAttempt"})
                except httpx.HTTPStatusError:
                    pass  # asleep, behind a wall or just spoken to: it stays close and tries again
                else:
                    t.update(tries=t["tries"] + 1, next=tick + AGAIN)
                    _release(t, places)
                    continue
            if t["since"] and tick - t["since"] > TIRED:
                t["next"] = tick + TIRED
                _release(t, places)
            elif (job := _job(who)) != "Follow" and job not in BUSY:
                watch._job(who, "Follow", i)
                t["since"] = t["since"] or tick


def _job(who: int) -> str:
    return str(((engine.game("GET", f"/api/v1/colonist/detailed?id={who}", 10) or {}).get("colonist_work_info") or {}).get("current_job") or "")


def _release(t: dict[str, Any], places: dict[int, tuple[int, int]]) -> None:
    """Back to their own work: without another job they would follow the animal for ever."""
    if t["since"] and t["who"] in places:
        watch._job(t["who"], "Goto", at=places[t["who"]])
    t["since"] = 0


def _end(i: int, t: dict[str, Any], places: dict[int, tuple[int, int]]) -> None:
    _release(t, places)
    del _tasks[i]
