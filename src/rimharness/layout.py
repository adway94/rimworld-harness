"""The base seen whole: a drawing, ready-made lots along a hall, and a review of every room, each turn.

The AI used to get a list of wall coordinates and one free spot, and its rooms ran over each other. The mod does not
help: it places plans without asking the game whether they fit, so a bed ordered on a wall tears the wall down and the
wall of a new room erases the planned door of its neighbor. Here the orders keep doors and furniture, as the game's
own build menu does, and whoever is shut in gets a way out.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import math
import re
import string
from collections import Counter, deque
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from typing import Any

import httpx

from rimharness import DATA, control, engine, knowledge, memory, sites

logger = logging.getLogger("rimharness")
Cell = tuple[int, int]
FILE = DATA / "layout.json"  # the lots and the orders not built yet, of each map
SIDE = 7  # a lot, walls included: 5x5 inside, the most a bedroom needs
STEP = SIDE - 1  # neighbors share a wall
HALL = 2
NEAR = 40  # cells from the colony center that count as the base
CHECKED = 300  # ordered cells looked up in the game each turn
FIRST = 2000  # cells looked up once per run, for plans nobody here ordered
DOOR = re.compile(r"[Dd]oor$")
IN_WALLS = re.compile(r"Wall|[Dd]oor|Cooler|Vent|Conduit|Fence")  # these may share or take the cell of a wall
LIGHT = re.compile(r"Lamp|Torch|Campfire|Brazier")
POWER = re.compile(r"Generator|Turbine|Battery")
FLOOR = re.compile(r"Floor|Tile|Concrete|Carpet|Flagstone|Paved")
COOKS = re.compile(r"Campfire|Stove")
PLAN = "Blueprint_"
SIZES = {"Bed": (1, 2), "DoubleBed": (2, 2), "SimpleResearchBench": (3, 2), "FueledStove": (3, 1),
         "ElectricStove": (3, 1), "TableButcher": (3, 1), "Table1x2c": (1, 2), "Table2x2c": (2, 2)}
GUIDE = """HOW A BASE WORKS (a guide, adapt it):
- Finish one room before ordering the next: walls, a door that opens to the hall or outdoors, light, furniture.
- Start with one lot where everybody sleeps and things are stored. Then a kitchen next to the food storage and away
  from through traffic, a bedroom each (25 cells is plenty), a place to eat and relax, then workshop, research, hospital.
- Neighbors share walls: a lot costs less wood than a separate building. Leave the hall and the cells by a door free.
- Nothing is forever. demolish takes away a room that is useless, badly placed or replaced by a better one, and gives
  back part of the materials. Look at what it holds first, and build the replacement before removing beds or a kitchen.
- Floors come last, in finished rooms: kitchen and hospital first, they keep them clean.
- A stockpile_zone inside a finished room keeps food and goods from spoiling outdoors."""

_built: dict[Cell, str] = memory.keep({}, "layout._built")  # def name of what stands on each cell
_plans: dict[Cell, str] = memory.keep({}, "layout._plans")  # ordered, not built yet
_leaving: set[Cell] = memory.keep(set(), "layout._leaving")  # walls and doors marked to come down
_unwanted: set[Cell] = memory.keep(set(), "layout._unwanted")  # plans of a demolished room that could not be erased yet
_stuff: dict[Cell, str] = memory.keep({}, "layout._stuff")  # what the AI asked each plan to be made of
_rock: set[Cell] = memory.keep(set(), "layout._rock")
_floors: set[Cell] = memory.keep(set(), "layout._floors")
_laying: dict[Cell, str] = memory.keep({}, "layout._laying")  # floors ordered, not laid yet
_uses: dict[Cell, str] = memory.keep({}, "layout._uses")  # what the room around a cell is meant for
_scanned: list[bool] = memory.keep([], "layout._scanned")  # whether this run looked for plans of its own already
_people: dict[str, Cell] = memory.keep({}, "layout._people")
_blocks: list[tuple[int, int, int]] = memory.keep([], "layout._blocks")  # x, z, columns: two rows of lots with a hall between
_researched: list[set[str]] = memory.keep([], "layout._researched")  # the finished projects, once the game told them
_seen: dict[str, Any] = memory.keep({"rooms": [], "problems": [], "drawing": "", "loose": []}, "layout._seen")


# ---------------------------------------------------------------- geometry

def footprint(x: int, z: int, size: tuple[int, int], rotation: int = 0) -> list[Cell]:
    """The cells a building takes, as the game works them out."""
    (w, h), r = size, rotation % 4
    if (w, h) != (1, 1):
        if r % 2:
            w, h = h, w
        x -= r in (2, 3) and w % 2 == 0
        z -= r in (1, 2) and h % 2 == 0
    x1, z1 = x - (w - 1) // 2, z - (h - 1) // 2
    return [(i, j) for i in range(x1, x1 + w) for j in range(z1, z1 + h)]


@cache
def _size(name: str) -> tuple[int, int]:
    found = re.search(r"size (\d+)x(\d+)", " ".join(knowledge.facts([name])))
    return (int(found[1]), int(found[2])) if found else SIZES.get(name, (1, 1))


def _barrier(name: str) -> bool:
    return name == "Wall" or bool(DOOR.search(name))


def _sides(c: Cell) -> list[Cell]:
    return [(c[0] + 1, c[1]), (c[0] - 1, c[1]), (c[0], c[1] + 1), (c[0], c[1] - 1)]


def _edge(r: sites.Rect) -> list[Cell]:
    return [c for c in sites._cells(r) if c[0] in (r[0], r[2]) or c[1] in (r[1], r[3])]


def _corner(r: sites.Rect, c: Cell) -> bool:
    return c[0] in (r[0], r[2]) and c[1] in (r[1], r[3])


def _to_be() -> dict[Cell, str]:
    """What will stand once every order is done."""
    return {c: d for c, d in _built.items() if c not in _leaving} | {c: d for c, d in _plans.items() if c not in _unwanted}


def _walls(planned: bool) -> tuple[set[Cell], set[Cell]]:
    """(cells nobody can cross, doors), as they stand or as they will once every order is built."""
    cells = _to_be() if planned else _built
    doors = {c for c, d in cells.items() if DOOR.search(d)}
    return {c for c, d in cells.items() if d == "Wall"} | _rock - doors, doors


def _flood(start: Iterable[Cell], closed: set[Cell], window: sites.Rect) -> set[Cell]:
    out = {c for c in start if c not in closed}
    todo = deque(out)
    while todo:
        for c in _sides(todo.popleft()):
            if c not in out and c not in closed and window[0] <= c[0] <= window[2] and window[1] <= c[1] <= window[3]:
                out.add(c)
                todo.append(c)
    return out


# ---------------------------------------------------------------- lots

def _lots() -> Iterator[tuple[str, sites.Rect, Cell]]:
    """(name, outer rectangle, door) of every lot."""
    for n, (x, z, columns) in enumerate(_blocks):
        for i in range(2 * columns):
            north = i < columns
            x1, z1 = x + STEP * (i % columns), z + (SIDE + HALL if north else 0)
            yield (f"{string.ascii_uppercase[n % 26]}{i + 1}", (x1, z1, x1 + STEP, z1 + STEP),
                   (x1 + STEP // 2, z1 if north else z1 + STEP))


def _outline(block: tuple[int, int, int]) -> sites.Rect:
    x, z, columns = block
    return x, z, x + STEP * columns, z + 2 * SIDE + HALL - 1


def _free(rect: sites.Rect, door: Cell) -> bool:
    """Nothing ordered inside nor on the door's side. The shared walls of a neighbor do not count."""
    taken = _built.keys() | _plans.keys()
    inside = (rect[0] + 1, rect[1] + 1, rect[2] - 1, rect[3] - 1)
    return not any(c in taken for c in (*sites._cells(inside), *((x, door[1]) for x in range(rect[0] + 1, rect[2]))))


def _plan_blocks(center: Cell) -> None:
    """Keep at least two free lots, opening another block of them when they run out."""
    if sum(_free(r, d) for _, r, d in _lots()) >= 2 or len(_blocks) >= 8:
        return
    taken = {(c[0] + dx, c[1] + dz) for c in (*_built, *_plans) for dx in (-1, 0, 1) for dz in (-1, 0, 1)} | _rock
    for b in _blocks:
        x1, z1, x2, z2 = _outline(b)
        taken.update(sites._cells((x1 - 2, z1 - 2, x2 + 2, z2 + 2)))
    solid = sites.ground()["solid"]
    for columns in (3, 2):
        if found := sites.find((STEP * columns + 1, 2 * SIDE + HALL), solid, taken, center, tries=40):
            _blocks.append((found[0], found[1], columns))
            return


def reserved() -> set[Cell]:
    """Cells to keep free of farms and stockpiles suggested elsewhere."""
    return {c for b in _blocks for c in sites._cells(_outline(b))}


# ---------------------------------------------------------------- reading the game

def _things_at(c: Cell) -> list[str]:
    at = {"map_id": 0, "position": {"x": c[0], "y": 0, "z": c[1]}}
    return [str(t.get("def_name")) for t in engine.game("GET", "/api/v1/map/things-at", 15, at) or []]


def _ordered_at(c: Cell) -> str:
    """The plan standing on a cell; the game does not list them, they are asked for one by one."""
    return next((n.removeprefix(PLAN) for n in _things_at(c) if n.startswith(PLAN) and not FLOOR.search(n)), "")


def _read(center: Cell) -> None:
    _built.clear()
    frames: dict[Cell, str] = {}
    laying: dict[Cell, str] = {}
    for b in engine.game("GET", "/api/v1/map/buildings?map_id=0", 15) or []:
        name, p, size = str(b.get("def") or b.get("def_name")), b["position"], b.get("size") or {}
        core = name.removeprefix("Frame_")
        cells = footprint(p["x"], p["z"], (int(size.get("x", 1)), int(size.get("z", 1))), int(b.get("rotation") or 0))
        for c in cells:
            if core != name and FLOOR.search(core):
                laying[c] = core
            elif core != name:
                frames[c] = core
            elif not _barrier(_built.get(c, "")):  # a conduit in a wall does not hide the wall
                _built[c] = core
    ore = engine.game("GET", "/api/v1/map/ore?map_id=0", 20) or {}
    _rock.clear()
    if isinstance(ore, dict):
        width = int(ore.get("map_width") or 1)
        _rock.update((i % width, i // width) for o in (ore.get("ores") or {}).values() for i in o["cells"])
        _rock.intersection_update(sites._cells(_around(center)))
    _people.clear()
    for c in engine.game("GET", "/api/v1/colonists", 10) or []:
        if p := c.get("position"):
            _people[str(c["name"])] = (int(p["x"]), int(p["z"]))

    d = engine.game("GET", "/api/v1/map/terrain?map_id=0", 20)
    _floors.clear()
    at = 0
    for count, kind in zip(d["grid"][::2], d["grid"][1::2], strict=False):
        if FLOOR.search(d["palette"][kind]):
            _floors.update((i % d["width"], i // d["width"]) for i in range(at, at + count))
        at += count

    saved = next((m for m in _kept() if _same(m["map"])), {})
    _blocks[:] = [tuple(b) for b in saved.get("blocks", [])]
    _uses.clear()
    _uses.update({(x, z): what for x, z, what in saved.get("uses", [])})
    _stuff.clear()
    _stuff.update({(x, z): stuff[0] for x, z, _, *stuff in saved.get("plans", []) if stuff})
    waiting = {(x, z): d for x, z, d, *_ in saved.get("plans", []) if _built.get((x, z)) != d and (x, z) not in frames}
    _leaving.clear()
    _leaving.update({(x, z) for x, z in saved.get("leaving", []) if _barrier(_built.get((x, z), ""))} - waiting.keys())
    asked = list(waiting)[:CHECKED]
    walls = [c for c, n in _built.items() if _barrier(n) and math.dist(c, center) <= NEAR]
    if walls and not _scanned:  # plans of an earlier run, or the player's
        xs, zs = [c[0] for c in walls], [c[1] for c in walls]
        asked = list(dict.fromkeys([*asked, *(c for c in sites._cells((min(xs) - 2, min(zs) - 2, max(xs) + 2, max(zs) + 2))
                                              if c not in frames and c not in _rock)]))[:FIRST]
    _scanned[:] = [True]
    floors = {(x, z): d for x, z, d in saved.get("floors", []) if (x, z) not in _floors and (x, z) not in laying}
    with ThreadPoolExecutor(8) as pool:
        there = dict(zip(asked, pool.map(_ordered_at, asked), strict=True))
        laying |= {c: d for (c, d), at in zip(floors.items(), pool.map(_things_at, floors), strict=True) if PLAN + d in at}
    _laying.clear()
    _laying.update(laying)
    _plans.clear()
    _plans.update({c: d for c, d in {**waiting, **there}.items() if d} | frames)
    _unwanted.clear()
    _unwanted.update((x, z) for x, z in saved.get("unwanted", []))
    for c in list(_unwanted):  # whatever was in the way may be gone, or somebody built it meanwhile
        if c not in _plans or _cancel(c):
            _unwanted.discard(c)
        if c not in _plans and _barrier(_built.get(c, "")):
            _mark([c], "Deconstruct")


def _map() -> list[Any]:
    """What this map looks like, to know it again: its size and the soil of some cells."""
    g = sites.ground()
    w, h = g["width"], g["height"]
    return [w, h, "".join("01"[(x, z) in g["soil"]] for x in range(5, w, w // 14) for z in range(5, h, h // 14))]


def _same(other: list[Any]) -> bool:
    """Floors and farms change a few cells, never most of them."""
    here = _map()
    return other[:2] == here[:2] and sum(a != b for a, b in zip(other[2], here[2], strict=True)) <= len(here[2]) // 10


def _kept() -> list[dict[str, Any]]:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save() -> None:
    others = [m for m in _kept() if not _same(m["map"])][-19:]
    engine.write_json(FILE, [*others, {"map": _map(), "blocks": _blocks, "plans": [[*c, d, material(c)] for c, d in _plans.items()],
                                 "floors": [[*c, d] for c, d in _laying.items()], "leaving": sorted(_leaving), "unwanted": sorted(_unwanted),
                                 "uses": [[*c, what] for c, what in _uses.items()]}])


def meant(cells: set[Cell], what: str) -> None:
    """Remember what a room is for."""
    for c in cells & _uses.keys():
        del _uses[c]
    _uses[min(cells)] = what
    _save()


def ordered(name: str, cells: Iterable[Cell], stuff: str) -> None:
    """Remember a plan that was placed without `building`."""
    for c in cells:
        _plans[c], _stuff[c] = name, stuff
        _leaving.discard(c)
        _unwanted.discard(c)
    _save()


def plans() -> list[tuple[Cell, str]]:
    """What is ordered and not built yet, cell by cell, floors included."""
    return [*_plans.items(), *_laying.items()]


def material(c: Cell) -> str:
    """What the plan on a cell is made of; empty when nobody said."""
    return _stuff.get(c, "")


def _around(center: Cell) -> sites.Rect:
    return center[0] - NEAR, center[1] - NEAR, center[0] + NEAR, center[1] + NEAR


# ---------------------------------------------------------------- reviewing

def _way_out(inside: set[Cell], reached: set[Cell], closed: set[Cell]) -> Cell | None:
    """The wall cell where a door would join a closed place with the outside."""
    cx, cz = (sum(c[i] for c in inside) / len(inside) for i in (0, 1))
    good = []
    for c in {n for i in inside for n in _sides(i)} & closed - _rock:
        for a, b in (((c[0] - 1, c[1]), (c[0] + 1, c[1])), ((c[0], c[1] - 1), (c[0], c[1] + 1))):
            if (a in inside and b in reached) or (b in inside and a in reached):
                good.append((math.dist(c, (cx, cz)), c))
    return min(good)[1] if good else None


def _review(center: Cell) -> None:
    """Every room there is or will be, and what is wrong with the base."""
    window = _around(center)
    closed, doors = _walls(planned=True)
    rim = _edge(window)
    outside = _flood(rim, closed | doors, window)
    reached = _flood(rim, closed, window)
    names = {(r[0] + 1, r[1] + 1, r[2] - 1, r[3] - 1): n for n, r, _ in _lots()}
    everything, rooms, problems = _to_be(), [], []
    left = {n for c in (*(c for c in closed if c not in _rock), *doors) for n in _sides(c)} - closed - doors - outside
    left &= set(sites._cells(window))
    while left:
        cells = _flood([left.pop()], closed | doors, window)
        left -= cells
        border = {n for c in cells for n in _sides(c)} - cells
        ring = {(c[0] + dx, c[1] + dz) for c in cells for dx in (-1, 0, 1) for dz in (-1, 0, 1)} - cells
        box = (min(c[0] for c in cells), min(c[1] for c in cells), max(c[0] for c in cells), max(c[1] for c in cells))
        if len(cells) < 2:
            continue  # the gap between two walls
        things = Counter(everything[c] for c in cells if c in everything)
        things = Counter({d: max(1, n // math.prod(_size(d))) for d, n in things.items()})
        room = {"name": names.get(box, f"R{box[0]}-{box[1]}"), "box": box, "ring": ring, "cells": cells, "things": things, "missing": sorted(ring & _plans.keys()),
                "doors": sorted(border & doors), "size": len(cells)}
        rooms.append(room)
        if not cells & reached and not cells & set(_people.values()):  # people shut in are told apart below
            fix = _way_out(cells, reached, closed)
            problems.append(f"{_where(room)} has no way in, not even once it is finished: " + _door_at(fix))
    rooms.sort(key=lambda r: ("-" in r["name"], r["name"]))
    useful = set().union(*(r["ring"] for r in rooms))
    loose = {c for c, d in everything.items() if d == "Wall" and math.dist(c, center) <= NEAR / 2} - useful

    now_closed, _ = _walls(planned=False)
    now = _flood(rim, now_closed, window)
    for name, c in _people.items():
        if c in now or c in now_closed or not (window[0] < c[0] < window[2] and window[1] < c[1] < window[3]):
            continue
        cage = _flood([c], now_closed, window)
        border = {n for i in cage for n in _sides(i)}
        soon = [d for d in sorted(border) if DOOR.search(_plans.get(d, ""))]
        problems.insert(0, f"{name} IS SHUT IN at x={c[0]},z={c[1]} and will starve: " + (
            f"the door ordered at x={soon[0][0]},z={soon[0][1]} lets them out, Construction=1 for them." if soon
            else _door_at(_way_out(cage, now, now_closed)) + " Construction=1 for them."))
    _seen.update(rooms=rooms, problems=problems, drawing=_draw(center), loose=_rows(loose))


def _rows(cells: set[Cell]) -> list[str]:
    """Cells told as straight rows, the longest first."""
    out, left = [], set(cells)
    while left:
        x, z = min(left)
        across = list(itertools.takewhile(left.__contains__, ((x + i, z) for i in range(len(left)))))
        up = list(itertools.takewhile(left.__contains__, ((x, z + i) for i in range(len(left)))))
        row = max(across, up, key=len)
        left -= set(row)
        (x1, z1), (x2, z2) = row[0], row[-1]
        out.append((len(row), f"x1={x1},z1={z1},x2={x2},z2={z2}"))
    return [text for _, text in sorted(out, reverse=True)]


def _door_at(c: Cell | None) -> str:
    return (f"blueprint Door at x={c[0]},z={c[1]}; it takes the place of the wall there." if c
            else "designate_area Deconstruct on one of its walls.")


def _where(room: dict[str, Any]) -> str:
    b = room["box"]
    return f"{room['name']} (inside x={b[0]}..{b[2]}, z={b[1]}..{b[3]})"


def _state_of(room: dict[str, Any]) -> str:
    """One room against the minimum: closed, with a door, lit and with something in it."""
    waiting = {d for c, d in _plans.items() if c in room["cells"]} - {d for c, d in _built.items() if c in room["cells"]}
    things = ", ".join((f"{d} x{n}" if n > 1 else d) + (" (ordered, not built)" if d in waiting else "")
                       for d, n in sorted(room["things"].items()))
    lacks = []
    if room["missing"]:
        lacks.append(f"walls or doors still to build: {len(room['missing'])}")
    if not room["doors"]:
        lacks.append("no door")
    lights = [d for d in room["things"] if LIGHT.search(d)]
    if not lights:
        lacks.append("no light (TorchLamp needs no power)")
    elif all("Standing" in d for d in lights) and not any(POWER.search(d) for d in _built.values()):
        lacks.append("its lamp has no power")
    if room["size"] < 9:
        lacks.append(f"only {room['size']} cells, tight")
    if laying := room["cells"] & _laying.keys():
        lacks.append(f"its floor, ordered, {len(laying)} cells to go")
    elif not lacks and not room["cells"] <= _floors:
        lacks.append("a floor")
    return (f"- {_where(room)}: {things or 'empty'}. " + ("To do: " + "; ".join(lacks) if lacks else "Complete") + "."
            + _worth(room))


def _worth(room: dict[str, Any]) -> str:
    """What the colony would lose without a room, or why it could go."""
    def elsewhere(kind: re.Pattern[str]) -> bool:
        return any(kind.search(d) and c not in room["cells"] for c, d in _built.items())

    here = {_built[c] for c in room["cells"] if c in _built}
    if any(COOKS.search(d) for d in here) and not elsewhere(COOKS):
        return " KEEP: the only place to cook."
    if beds := sum(n for d, n in room["things"].items() if "Bed" in d and d in here):
        return f" In use: {beds} bed{'s' * (beds > 1)}."
    if here:
        return " In use."
    if not room["ring"] & _built.keys():
        return " Not started: demolish cancels it."
    return " It could go: nothing in it." if room["size"] < 9 else ""


# ---------------------------------------------------------------- drawing

def _draw(center: Cell) -> str:
    """The base from above, north up."""
    cells = {**_built, **_plans}
    shown = [c for c in (*cells, *reserved()) if math.dist(c, center) <= NEAR]
    if not shown:
        return ""
    x1, x2 = min(c[0] for c in shown) - 1, max(c[0] for c in shown) + 1
    z1, z2 = min(c[1] for c in shown) - 1, max(c[1] for c in shown) + 1
    grid = {c: "^" for c in _rock}
    for name, rect, door in _lots():
        if _free(rect, door):
            grid |= {(rect[0] + 2 + i, rect[1] + 3): ch for i, ch in enumerate(name)}
    for c, d in cells.items():
        mark = "#" if d == "Wall" else "D" if DOOR.search(d) else "b" if "Bed" in d or d == "SleepingSpot" else "o"
        grid[c] = {"#": "+", "D": "d"}.get(mark, mark) if c in _plans else mark
    grid |= dict.fromkeys(_leaving, "x") | dict.fromkeys(_people.values(), "@")
    ruler = "".join(str(x // 10 % 10) if x % 10 == 0 else " " for x in range(x1, x2 + 1))
    return "\n".join([
        f"x from {x1} to {x2}; the digits on top mark x = {x1 + -x1 % 10}, {x1 + -x1 % 10 + 10}...", f"     {ruler}",
        *(f"{z:>4} " + "".join(grid.get((x, z), ".") for x in range(x1, x2 + 1)) for z in range(z2, z1 - 1, -1))])


# ---------------------------------------------------------------- orders

def room(params: dict[str, Any]) -> dict[str, Any]:
    """The plan of a closed room: its walls and one door. Doors, furniture and rock already there stay."""
    if lot := str(params.get("lot") or "").strip().upper():
        found = {n: (r, d) for n, r, d in _lots()}
        if lot not in found:
            raise ValueError(f"there is no lot {lot}. Lots: {', '.join(found) or 'none'}")
        rect, asked = found[lot]
    else:
        try:
            (x1, x2), (z1, z2) = (sorted((int(params[a]), int(params[b]))) for a, b in (("x1", "x2"), ("z1", "z2")))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('room needs "lot", or the outer corners x1, z1, x2, z2') from exc
        if not (3 <= x2 - x1 + 1 <= 60 and 3 <= z2 - z1 + 1 <= 60):
            raise ValueError(f"a room needs 3 to 60 cells per side to have an inside, got {x2 - x1 + 1}x{z2 - z1 + 1}")
        rect, asked = (x1, z1, x2, z2), ((x1 + x2) // 2, z1)
        if params.get("door_x") is not None and params.get("door_z") is not None:
            asked = int(params["door_x"]), int(params["door_z"])
    edge = _edge(rect)
    _mark([c for c in edge if c in _leaving], "Remove-all")  # a wall about to come down stays, or it would leave a gap
    _unwanted.difference_update(edge)
    closed, doors = _walls(planned=True)
    there = _to_be()

    def beyond(c: Cell) -> tuple[Cell, Cell]:
        """The cells a door at c joins: the one inside and the one outside."""
        (x, z), (x1, z1, x2, z2) = c, rect
        dx, dz = (x == x2) - (x == x1), (z == z2) - (z == z1)
        return (x - dx, z - dz), (x + dx, z + dz)

    fits = [c for c in edge if not _corner(rect, c) and c not in _rock and (c in doors or there.get(c, "Wall") == "Wall")
            and beyond(c)[0] not in closed]
    # a neighbor's door that would end up against this wall gets a door here too
    facing = {c for c in fits if c not in there and beyond(c)[1] in doors}
    window = _around(((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2))
    outdoors = _flood(_edge(window), (closed | set(edge)) - doors - facing, window)
    out = [c for c in fits if beyond(c)[1] in outdoors]
    new = set(facing)
    if not any(c in doors or c in facing for c in out) or asked in out:
        best = min(out or fits, key=lambda c: math.dist(c, asked), default=((rect[0] + rect[2]) // 2, rect[1]))
        new |= {best} - doors
    add = {c: "Door" if c in new else "Wall" for c in edge if c in new or (c not in there and c not in _rock)}
    if not add:
        raise ValueError(f"{lot or 'that room'} stands or is ordered, nothing to add: furnish makes it a kitchen, a bedroom or any other")
    stuff = str(params.get("stuff_def") or "WoodLog")
    _plans.update(add)
    _stuff.update(dict.fromkeys(add, stuff))
    _save()
    return {
        "map_id": int(params.get("map_id", 0)), "position": {"x": rect[0], "y": 0, "z": rect[1]},
        "blueprint": {"width": rect[2] - rect[0] + 1, "height": rect[3] - rect[1] + 1, "floors": [], "buildings": [
            {"def_name": d, "stuff_def_name": stuff, "rel_x": c[0] - rect[0], "rel_z": c[1] - rect[1], "rotation": 0}
            for c, d in add.items()]},
        "clear_obstacles": True}


def locked(name: str) -> list[str]:
    """The research a building or floor still waits for: the game leaves it out of its build menu until then."""
    needs = re.search(r"requires research ([^;]+)", " ".join(knowledge.facts([name])))
    return [x for x in needs[1].split(", ") if x not in _researched[0]] if needs and _researched else []


def _check_research(name: str) -> None:
    if missing := locked(name):
        raise ValueError(f"{name} can't be built yet, it needs the research {' and '.join(missing)} (research_target)")


def building(params: dict[str, Any]) -> None:
    """Check a single building the way the game's own build menu does, because the mod skips it."""
    name, at = str(params.get("def_name") or "Wall"), (int(params["x"]), int(params["z"]))
    _check_research(name)
    size, turn = _size(name), int(params.get("rotation") or 0)
    cells, there = footprint(*at, size, turn), _to_be()
    if not IN_WALLS.search(name):
        for c in cells:
            if c in there and not re.search(r"Conduit", there[c]):
                free = _room_for(at, size, turn)
                raise ValueError(f"{name} does not fit at x={at[0]},z={at[1]}: {there[c]} is at x={c[0]},z={c[1]}" + (
                    f". Free spot: x={free[0]},z={free[1]}, rotation {turn}" if free else ", and there is no room around it"))
    if _barrier(name) or not IN_WALLS.search(name):
        _plans.update(dict.fromkeys(cells, name))
        _leaving.difference_update(cells)
        _unwanted.difference_update(cells)
        _stuff.update(dict.fromkeys(cells, str(params.get("stuff_def") or "")))
        _save()


def _room_for(at: Cell, size: tuple[int, int], turn: int) -> Cell | None:
    """The nearest place for a building in the same room, leaving the doors free."""
    closed, doors = _walls(planned=True)
    taken = _built.keys() | _plans.keys() | _rock | {n for d in doors for n in _sides(d)}
    inside = next((r["cells"] for r in _seen["rooms"] if at in r["cells"]), None)
    if inside is None:  # the order fell on a wall: any room next to it
        inside = next((r["cells"] for r in _seen["rooms"] if set(_sides(at)) & r["cells"]), None)
    spots = [c for c in sites._cells((at[0] - 6, at[1] - 6, at[0] + 6, at[1] + 6))
             if all(i not in taken and (inside is None or i in inside) for i in footprint(*c, size, turn))]
    return min(spots, key=lambda c: math.dist(c, at), default=None)


def _cells_of(params: dict[str, Any]) -> tuple[str, set[Cell]]:
    """The inside of the room or lot an order names."""
    name = str(params.get("room") or params.get("lot") or "").strip().upper()
    if found := next((r for r in _seen["rooms"] if r["name"] == name), None):
        return name, found["cells"]
    for n, r, _ in _lots():
        if n == name:
            return name, set(sites._cells((r[0] + 1, r[1] + 1, r[2] - 1, r[3] - 1)))
    raise ValueError(f"there is no room {name or '(none given)'}. Rooms: {', '.join(r['name'] for r in _seen['rooms']) or 'none'}")


def demolish(params: dict[str, Any]) -> None:
    """Take a room away: only the walls no other room needs. The furniture stays where it is."""
    name, cells = _cells_of(params)
    around = {(c[0] + dx, c[1] + dz) for c in cells for dx in (-1, 0, 1) for dz in (-1, 0, 1)} - cells
    others = set().union(*(r["cells"] for r in _seen["rooms"] if not r["cells"] & cells))
    mine = {c for c in around if not any((c[0] + dx, c[1] + dz) in others for dx in (-1, 0, 1) for dz in (-1, 0, 1))}
    standing = [c for c in mine if _barrier(_built.get(c, ""))]
    _mark(sorted(standing), "Deconstruct")
    ordered = [c for c in mine if c in _plans and c not in _built]
    _unwanted.update(c for c in ordered if not _cancel(c))
    if not standing and not ordered:
        raise ValueError(f"every wall of {name} is shared with another room, or there is nothing to remove")
    _seen["rooms"] = [r for r in _seen["rooms"] if not r["cells"] & cells]  # its neighbor may go this same turn
    _save()


def _mark(cells: list[Cell], order: str) -> None:
    """Mark walls to come down, or take the mark away."""
    for x, z in cells:
        at = {"x": x, "y": 0, "z": z}
        engine.game("POST", "/api/v1/order/designate/area", 10, {"map_id": 0, "type": order, "point_a": at, "point_b": at})
    marked({"type": order}, set(cells))


def marked(params: dict[str, Any], cells: set[Cell] | None = None) -> None:
    """Remember an order on an area that brings walls down: the game does not tell which ones are marked."""
    kind = str(params.get("type") or "").lower()
    if kind not in ("deconstruct", "remove-all"):
        return
    if cells is None:
        x, z = int(params.get("x1", params.get("x", 0))), int(params.get("z1", params.get("z", 0)))
        x2, z2 = int(params.get("x2", x)), int(params.get("z2", z))
        cells = set(sites._cells((min(x, x2), min(z, z2), max(x, x2), max(z, z2))))
    if kind == "deconstruct":
        _leaving.update(c for c in cells if _barrier(_built.get(c, "")))
    else:
        _leaving.difference_update(cells)
    _save()


def _cancel(c: Cell) -> bool:
    """Erase a plan. The mod erases all there is on the cell, people included: only where there is nothing else."""
    there = _things_at(c)
    if not any(n.startswith((PLAN, "Frame_")) for n in there) or any(
            "Tree" in n or not n.startswith((PLAN, "Frame_", "Plant_", "Filth")) for n in there):
        return False
    at = {"x": c[0], "y": 0, "z": c[1]}
    engine.game("POST", "/api/v1/map/destroy/rect", 10, {"map_id": 0, "point_a": at, "point_b": at})
    _plans.pop(c, None)
    return True


def floor(params: dict[str, Any]) -> None:
    """Order a floor for a whole room."""
    name, cells = _cells_of(params)
    kind = str(params.get("def_name") or "WoodPlankFloor")
    _check_research(kind)
    todo = sorted(cells - _floors - _rock - _laying.keys())
    if not todo:
        raise ValueError(f"{name} has a floor already, laid or ordered")
    engine.game("POST", "/api/v1/builder/blueprint", 15, {
        "map_id": 0, "position": {"x": 0, "y": 0, "z": 0}, "clear_obstacles": True,
        "blueprint": {"width": 1, "height": 1, "buildings": [],
                      "floors": [{"def_name": kind, "rel_x": x, "rel_z": z} for x, z in todo]}})
    if not any(n == PLAN + kind for n in _things_at(todo[0])):  # the mod skips what it does not know, without a word
        raise ValueError(f"the game did not take {kind} as a floor; try WoodPlankFloor or Concrete")
    _laying.update(dict.fromkeys(todo, kind))
    _save()


# ---------------------------------------------------------------- every turn

def _look(center: Cell) -> None:
    _read(center)
    _plan_blocks(center)
    _save()
    _review(center)


async def survey(state: Any) -> Any:
    """Look at the base before the agents think. Returns the state without its long list of sound walls."""
    _seen.update(rooms=[], problems=[], drawing="", loose=[])
    _researched[:] = [set(state.research.completed)]
    terrain = state.map.terrain
    if not terrain:
        return state
    try:
        await asyncio.to_thread(_look, tuple(terrain.colony_center))
        control.report("base", problems=_seen["problems"], drawing=_seen["drawing"], rooms=[_state_of(r) for r in _seen["rooms"]])
        seen = [s for s in state.map.structures if s.def_name != "Wall" or s.hit_points < s.max_hit_points / 2]
        return state.model_copy(update={"map": state.map.model_copy(update={"structures": seen})})
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("could not review the base", exc_info=True)
        return state


def free_lots() -> list[str]:
    return [n for n, r, d in _lots() if _free(r, d)]


def problems() -> list[str]:
    return list(_seen["problems"][:8])


def text(builds: bool) -> str:
    """The base in the prompt of an agent: everything for those who build, only the rooms for the others."""
    if not _seen["drawing"]:
        return ""
    p = ["BASE PLAN, reviewed this turn with what stands and what is ordered:"]
    if builds and (wrong := problems()):
        p.append("PROBLEMS, solve these first:\n" + "\n".join(f"- {x}" for x in wrong))
    if rooms := [_state_of(r) for r in _seen["rooms"][:20]]:
        p.append("ROOMS:\n" + "\n".join(rooms))
    if _leaving:
        p.append(f"COMING DOWN: {len(_leaving)} walls and doors of demolished rooms, when somebody on Construction gets to them.")
    if builds and _seen["loose"]:
        p.append("LOOSE WALLS, part of no room. Use them, or take them away with designate_area Deconstruct and get material "
                 f"back: {'; '.join(_seen['loose'][:6])}.")
    if builds:
        free = [f"- {n}: inside x={r[0] + 1}..{r[2] - 1}, z={r[1] + 1}..{r[3] - 1}, door x={d[0]},z={d[1]}"
                for n, r, d in _lots() if _free(r, d)]
        if free:
            p.append('FREE LOTS, 5x5 inside, on both sides of a hall. The action room with {"lot": "' + free[0][2:4]
                     + '", "stuff_def": "WoodLog"} builds one whole, with about 140 of its material, less when it shares walls:\n' + "\n".join(free))
        p.append("DRAWING, north up (# wall, D door, + and d the same but not built yet, b bed, o other furniture, x coming down, "
                 "^ rock, @ colonist, A1 free lot):\n" + _seen["drawing"])
        p.append(GUIDE)
    return "\n".join(p)
