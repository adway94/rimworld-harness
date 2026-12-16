"""What each room is for: the kinds of room the game knows, and furnishing one whole.

RimWorld decides what a room is by what stands in it, and people live better with a place for each thing. The agents used to
order furniture piece by piece, guessing coordinates. Here one order puts the pieces of a kitchen, a dining room or a hospital
where they fit: against the walls, with the front of each workbench free and a way to walk through.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

from rimharness import engine, knowledge, layout, memory, supply, watch
from rimharness.layout import Cell

ROOMS: dict[str, dict[str, Any]] = json.loads(Path(__file__).with_name("rooms.json").read_text(encoding="utf-8"))
SAME = {"prison": "PrisonCell", "jail": "PrisonCell", "cell": "PrisonCell", "infirmary": "Hospital", "dininghall": "DiningRoom",
        "dining": "DiningRoom", "recreationroom": "RecRoom", "recreation": "RecRoom", "storage": "Storeroom", "warehouse": "Storeroom",
        "researchroom": "Laboratory", "lab": "Laboratory", "temple": "WorshipRoom", "stable": "Barn", "dormitory": "Barracks"}
USUAL = ("Kitchen", "DiningRoom", "Bedroom", "Storeroom", "RecRoom", "Hospital", "Laboratory", "Workshop")  # what any colony wants
SEAT = re.compile(r"Stool|Chair|Armchair")
TABLE = re.compile(r"^Table\dx\dc$|^ChessTable$|^GameOfUrBoard$")  # with seats around
BED = re.compile(r"^(Hospital|Double|Royal)?Bed$|^Bedroll(Double)?$|^(Double)?SleepingSpot$")  # for people
NO_FRONT = re.compile(r"Bed|Spot|Platform|Altar|Throne|Pew|ToyBox|Decoration|Monitor|Cabinet|Bookcase|Pin$|Blackboard|Casket|Sleeping|Crib|Shelf|Lamp|Torch|Dresser|EndTable|Sarcophagus|Grave")  # used from any side


def kind(name: Any) -> str:
    """The kind of room that a name means."""
    plain = re.sub(r"[^a-z]", "", str(name or "").lower())
    found = next((k for k in ROOMS if k.lower() == plain), SAME.get(plain, ""))
    if not found:
        raise ValueError(f"there is no kind of room {name!r}. Kinds: {', '.join(ROOMS)}")
    return found


def _why_not(piece: str) -> str:
    """What the colony still lacks to build and use a piece, or nothing."""
    facts = " ".join(knowledge.facts([piece]))
    if missing := layout.locked(piece):
        return f"needs the research {' and '.join(missing)}"
    if "power uses" in facts and not any(layout.POWER.search(d) for d in layout._built.values()):
        return "needs power"
    asks = re.search(r"needs Construction (\d+)", facts)
    if asks and watch._people and int(asks[1]) > max(int(p["skills"].get("construction") or 0) for p in watch._people):
        return f"needs somebody with Construction {asks[1]}"
    return ""


def _choice(options: list[str]) -> str:
    """The best piece that can be built now, or nothing."""
    return next((d for d in options if not _why_not(d)), "")


def _front(at: Cell, turn: int) -> Cell:
    """Where somebody stands to use a workbench."""
    dx, dz = ((0, -1), (-1, 0), (0, 1), (1, 0))[turn]
    return at[0] + dx, at[1] + dz


def _together(cells: set[Cell]) -> bool:
    if not cells:
        return False
    seen = {next(iter(cells))}
    todo = list(seen)
    while todo:
        for c in layout._sides(todo.pop()):
            if c in cells and c not in seen:
                seen.add(c)
                todo.append(c)
    return len(seen) == len(cells)


class _Floor:
    """The inside of a room while pieces go in."""

    def __init__(self, cells: set[Cell]) -> None:
        self.cells = cells
        there = layout._to_be()
        doors = {c for c, d in there.items() if layout.DOOR.search(d)}
        self.free = {c for c in cells if c not in there and c not in layout._rock}
        self.keep = {n for d in doors for n in layout._sides(d)} & cells  # in front of the doors
        self.seats = [n for c, d in there.items() if c in cells and TABLE.search(d) for n in layout._sides(c)]  # around what stands

    def put(self, name: str) -> tuple[Cell, int] | None:
        """Choose a place for one piece and take it."""
        size, best = layout._size(name), None
        if SEAT.search(name):
            at = next((c for c in self.seats if c in self.free and _together(self.free - {c})), None)
            if at is None:
                return None
            self.free.discard(at)
            self.keep.discard(at)
            self.seats.remove(at)
            return at, 0
        for c in sorted(self.cells):
            for turn in range(4) if not NO_FRONT.search(name) and not TABLE.search(name) else (0, 1):
                taken = set(layout.footprint(*c, size, turn))
                front = None if NO_FRONT.search(name) or TABLE.search(name) else _front(c, turn)
                rest = self.free - taken
                if not taken <= self.free - self.keep or (front and front not in rest) or not _together(rest):
                    continue
                beside = {n for t in taken for n in layout._sides(t)} - taken
                if not beside & rest:
                    continue
                walls = len(beside - self.cells)
                score = (-walls if TABLE.search(name) else walls, min((abs(c[0] - k[0]) + abs(c[1] - k[1]) for k in self.keep), default=0))
                if best is None or score > best[0]:
                    best = score, c, turn, taken, front, beside
        if best is None:
            return None
        _, at, turn, taken, front, beside = best
        self.free -= taken
        if front:
            self.keep.add(front)
        self.seats = [front] if front else sorted(beside) if TABLE.search(name) else self.seats
        return at, turn


def _lacks(what: str, things: dict[str, int]) -> list[tuple[list[str], int]]:
    """(options, how many more) of the pieces that a room of that kind still lacks."""
    out = [(p["any"], p["count"] - sum(things.get(d, 0) for d in p["any"])) for p in ROOMS[what]["furniture"]]
    if not any(layout.LIGHT.search(d) for d in things):
        out.append((["TorchLamp"], 1))
    return [(options, n) for options, n in out if n > 0]


def furnish(params: dict[str, Any]) -> None:
    """Order all that a kind of room needs and is not there, and the room itself when it is a free lot."""
    what = kind(params.get("as") or params.get("kind") or params.get("type"))
    name, cells = layout._cells_of(params)
    if name in layout.free_lots():
        engine.game("POST", "/api/v1/builder/blueprint", 15, layout.room({"lot": name, "stuff_def": params.get("stuff_def") or "WoodLog"}))
    there = layout._to_be()
    things: dict[str, int] = {}
    for c in cells & there.keys():
        things[there[c]] = things.get(there[c], 0) + 1
    things = {d: max(1, n // (layout._size(d)[0] * layout._size(d)[1])) for d, n in things.items()}
    inside, pieces, left = _Floor(cells), [], []
    for options, n in _lacks(what, things):
        piece = _choice(options)
        for _ in range(n):
            if piece and (found := inside.put(piece)):
                pieces.append((piece, *found))
            else:
                size = "x".join(map(str, layout._size(piece)))
                left.append(f"{piece} (no room for its {size} cells" + ("" if NO_FRONT.search(piece) else " and the free cell in front")
                            + "; a free lot has room)" if piece else f"{options[-1]} ({_why_not(options[-1])})")
                break
    layout.meant(cells, what)
    stored = what == "Storeroom" and _store(name, cells)
    if not pieces and not stored:
        raise ValueError(f"{name} got nothing new as {what}: " + (f"it lacks {'; '.join(left)}" if left else "it has all its furniture"))
    if not pieces:
        return
    plans = []
    for piece, at, turn in pieces:
        amount, usual, _ = supply.cost(piece)
        stuff = usual if amount else None
        plans.append({"def_name": piece, "stuff_def_name": stuff, "rel_x": at[0], "rel_z": at[1], "rotation": turn})
        layout.ordered(piece, layout.footprint(*at, layout._size(piece), turn), stuff or "")
    engine.game("POST", "/api/v1/builder/blueprint", 15, {
        "map_id": 0, "position": {"x": 0, "y": 0, "z": 0}, "clear_obstacles": True,
        "blueprint": {"width": 1, "height": 1, "floors": [], "buildings": plans}})


def _store(name: str, cells: set[Cell]) -> bool:
    """A storeroom holds things only with a stockpile inside: one zone over its floor, as the player would draw it."""
    xs, zs = [c[0] for c in cells], [c[1] for c in cells]
    try:
        engine.game("POST", "/api/v1/map/zone/stockpile", 10, {"map_id": 0, "name": f"{name} storeroom",
                                                               "point_a": {"x": min(xs), "y": 0, "z": min(zs)},
                                                               "point_b": {"x": max(xs), "y": 0, "z": max(zs)}})
        return True
    except httpx.HTTPStatusError:  # every cell has a zone already, or the game refuses them
        return False


def use(room: dict[str, Any]) -> str:
    """What a room is meant for, or is, going by what it has."""
    if said := next((layout._uses[c] for c in room["cells"] if c in layout._uses), ""):
        return said
    beds = sum(n for d, n in room["things"].items() if BED.search(d))
    if beds:
        return "Bedroom" if beds == 1 else "Barracks"
    return next((k for k, r in ROOMS.items() if any(d in room["things"] for d in r["furniture"][0]["any"])), "")


REINSTALL = "/api/v1/map/building/reinstall"  # a newer RIMAPI: the game's Reinstall tool
_standing: list[dict[str, Any]] = memory.keep([], "places._standing")  # furniture away from a room of its kind, this turn


ALIKE = ({"Bedroom", "Barracks"}, {"PrisonCell", "PrisonBarracks"})  # one use, alone or shared


def homes(def_name: str) -> list[str]:
    """The kinds of room a piece of furniture belongs to."""
    return [k for k, r in ROOMS.items() if any(def_name in p["any"] for p in r["furniture"])]


def look() -> None:
    """Which furniture stands outside every room, or alone in a room meant for something else: where moving it could pay."""
    _standing.clear()
    if not layout._seen["rooms"]:
        return
    try:
        found = engine.game("GET", "/api/v1/map/buildings?map_id=0", 10) or []
    except (httpx.HTTPError, ValueError):
        return
    for b in found if isinstance(found, list) else []:
        d, at = str(b.get("def") or ""), b.get("position") or {}
        if d.endswith("Spot") or not (kinds := homes(d)):
            continue
        cell = (at.get("x"), at.get("z"))
        room = next((r for r in layout._seen["rooms"] if cell in r["cells"]), None)
        what = use(room) if room else ""
        if room is None:
            _standing.append({"id": b.get("id"), "def": d, "at": cell, "where": "outside every room", "kinds": kinds})
        elif len(kinds) == 1 and what and what not in kinds and not any({what, *kinds} <= same for same in ALIKE):
            _standing.append({"id": b.get("id"), "def": d, "at": cell, "where": f"in {what} {room['name']}", "kinds": kinds})
        if _standing and _standing[-1]["id"] == b.get("id"):
            _standing[-1]["works"] = "WorkTable" in str(b.get("type")) or "ResearchBench" in str(b.get("type"))
    _standing.sort(key=lambda s: not s.get("works"))  # where the work is done first: that is what a room speeds up


def move_building(params: dict[str, Any]) -> None:
    """Mark a building to be moved, as the game's Reinstall tool does: somebody takes it down and builds it at the new place."""
    if not engine.offers(REINSTALL):
        raise ValueError("this version of RIMAPI cannot move buildings")
    wanted = str(params.get("building") or params.get("building_id") or params.get("id") or params.get("def_name") or "").strip()
    found = engine.game("GET", "/api/v1/map/buildings?map_id=0", 10) or []
    mine = [b for b in found if wanted and wanted.lower() in (str(b.get("id")), str(b.get("def") or "").lower())]
    loose = {s["id"] for s in _standing}
    mine.sort(key=lambda b: b.get("id") not in loose)  # by name: the one out of place first
    if not mine:
        raise ValueError(f"no building {wanted or '(none given)'}: move_building needs \"building\", an id or def name, "
                         "and the new \"x\" and \"z\"")
    try:
        engine.game("POST", REINSTALL, 15, {"map_id": 0, "building_id": int(mine[0]["id"]), "rotation": int(params.get("rotation") or 0),
                                             "position": {"x": int(params["x"]), "y": 0, "z": int(params["z"])}})
    except KeyError as e:
        raise ValueError("move_building needs the new \"x\" and \"z\"") from e
    except httpx.HTTPStatusError as e:
        raise ValueError(engine.reason(e)) from e


def text(full: bool) -> str:
    """The kinds of room there are, which the base has and what they lack. The short version is for the chief."""
    if not layout._seen["drawing"]:
        return ""
    has: dict[str, list[str]] = {}
    for r in layout._seen["rooms"]:
        if what := use(r):
            lacks = [f"{_choice(options) or options[-1] + ', which ' + _why_not(options[-1])}" + (f" x{n}" if n > 1 else "") for options, n in _lacks(what, r["things"])]
            has.setdefault(what, []).append(r["name"] + (f" (lacks {', '.join(lacks)})" if lacks else ""))
    p = []
    if has:
        p.append("WHAT THE ROOMS ARE: " + "; ".join(f"{k} {', '.join(v)}" for k, v in has.items()) + ".")
    if wanted := [k for k in USUAL if k not in has and not (k == "Bedroom" and "Barracks" in has)]:
        p.append("ROOMS THE BASE DOES NOT HAVE: " + "; ".join(f"{k}, {ROOMS[k]['purpose'][0].lower() + ROOMS[k]['purpose'][1:]}" for k in wanted[:4]))
    if _standing:
        p.append("FURNITURE AWAY FROM ITS ROOM (a game fact, not an order; moving it costs a colonist's time): " + "; ".join(
            f"{s['def']} id {s['id']} at x={s['at'][0]},z={s['at'][1]}, {s['where']} (belongs in {' or '.join(s['kinds'])})" for s in _standing[:8])
                 + (". move_building takes one to a new place with its quality: somebody takes it down and builds it again there"
                    if full and engine.offers(REINSTALL) else ""))
    if full:
        p.append('The action furnish makes a room whole: {"room": "A1", "as": "Kitchen"} orders the furniture it lacks where it fits, and '
                 f"the walls too if A1 is a free lot. Kinds: {', '.join(ROOMS)}.")
    return "\n".join(p)
