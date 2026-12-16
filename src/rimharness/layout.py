"""The base seen whole: a drawing, ready-made lots along a hall, and a review of every room, each turn.

The AI used to get a list of wall coordinates and one free spot, and its rooms ran over each other. The mod does not
help: it places plans without asking the game whether they fit, so a bed ordered on a wall tears the wall down and the
wall of a new room erases the planned door of its neighbor. Here the orders keep doors and furniture, as the game's
own build menu does, and whoever is shut in gets a way out.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import string
from collections import deque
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
SPACE = ("A small lot fits one bedroom or one prison cell; a big lot a kitchen, dining room, workshop, storeroom, hospital or "
         "barracks. Another size: room takes the outer corners x1, z1, x2, z2 instead of a lot, as big as its use asks. The game scores a room's "
         "space at 1.4 for each free cell and 0.5 for each cell with furniture walked over (a 5x5 inside with a bed is about 33)")
STEP = SIDE - 1  # neighbors share a wall
HALL = 2
DEEP = 9  # a big lot, walls included: 11x7 inside, two small lots wide
STREET = 4  # small lots along one block of a street; half as many big ones face them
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
- Start with one big lot where everybody sleeps, as barracks: a small lot holds two or three beds and nothing more.
  Workbenches go in another big lot, not among the beds. Then a kitchen next to the food storage and away from through
  traffic, a bedroom each in the small lots (25 cells is plenty), a place to eat and relax, then workshop, research,
  hospital.
- Neighbors share walls: a lot costs less wood than a separate building. Leave the hall and the cells by a door free.
- The lots run along one street that grows from the middle of the base. Put rooms that work together side by side:
  the storeroom by the kitchen, the kitchen by the dining room; bedrooms together, away from the workshop's noise.
  A room alone in a far corner is walked to every day.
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
# x, z, columns: two rows of small lots with a hall between; a fourth item "street" makes it a block of a street: small
# lots south of the hall, big ones north, and the next block continues the hall sharing the end wall
_blocks: list[tuple[Any, ...]] = memory.keep([], "layout._blocks")
_researched: list[set[str]] = memory.keep([], "layout._researched")  # the finished projects, once the game told them
_offsets: dict[str, tuple[int, int] | None] = memory.keep({}, "layout._offsets")  # where its user stands, by def
_unstandable: dict[str, bool] = memory.keep({}, "layout._unstandable")  # by def, as the game data says
_used: dict[Cell, tuple[str, Cell]] = memory.keep({}, "layout._used")  # built things used from a cell: (def, that cell)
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


def offset(name: str) -> tuple[int, int] | None:
    """Where somebody stands to use a building, from its center as it is built unturned, as the game data says."""
    if name not in _offsets:
        found = re.search(r"used from the cell at offset \(x (-?\d+), z (-?\d+)\)", " ".join(knowledge.facts([name])))
        _offsets[name] = (int(found[1]), int(found[2])) if found else None
    return _offsets[name]


def user_cell(at: Cell, name: str, rotation: int) -> Cell | None:
    """The cell from which a building is used, turned as it is."""
    if (o := offset(name)) is None:
        return None
    dx, dz = o
    for _ in range(rotation % 4):  # each turn goes clockwise, as the game turns it
        dx, dz = dz, -dx
    return at[0] + dx, at[1] + dz


def blocked(c: Cell, but: Iterable[Cell] = ()) -> str:
    """What stands, or is ordered, on a cell where nobody can stand: a wall, rock, a stove, a table. Cells in but do not count."""
    if c in _rock:
        return "rock"
    name = "" if c in set(but) else _to_be().get(c, "")
    if not name or DOOR.search(name):
        return ""
    if name not in _unstandable:
        facts = " ".join(knowledge.facts([name]))
        _unstandable[name] = bool(re.search(r"impassable|walked through, not stood on", facts))
    return name if _barrier(name) or IN_WALLS.search(name) or _unstandable[name] else ""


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
    for n, (x, z, columns, *street) in enumerate(_blocks):
        if street:
            big = [(x + 2 * STEP * i, z + SIDE + HALL, x + 2 * STEP * (i + 1), z + SIDE + HALL + DEEP - 1) for i in range(columns // 2)]
            small = [(x + STEP * i, z, x + STEP * (i + 1), z + STEP) for i in range(columns)]
            for i, r in enumerate(big + small):
                yield f"{string.ascii_uppercase[n % 26]}{i + 1}", r, ((r[0] + r[2]) // 2, r[1] if i < len(big) else r[3])
            continue
        for i in range(2 * columns):
            north = i < columns
            x1, z1 = x + STEP * (i % columns), z + (SIDE + HALL if north else 0)
            yield (f"{string.ascii_uppercase[n % 26]}{i + 1}", (x1, z1, x1 + STEP, z1 + STEP),
                   (x1 + STEP // 2, z1 if north else z1 + STEP))


def _outline(block: tuple[Any, ...]) -> sites.Rect:
    x, z, columns, *street = block
    return x, z, x + STEP * columns, z + SIDE + HALL + (DEEP if street else SIDE) - 1


def big(rect: sites.Rect) -> bool:
    return (rect[2] - rect[0] - 1) * (rect[3] - rect[1] - 1) > 25


def _free(rect: sites.Rect, door: Cell) -> bool:
    """Nothing ordered inside nor on the door's side. The shared walls of a neighbor do not count."""
    taken = _built.keys() | _plans.keys()
    inside = (rect[0] + 1, rect[1] + 1, rect[2] - 1, rect[3] - 1)
    return not any(c in taken for c in (*sites._cells(inside), *((x, door[1]) for x in range(rect[0] + 1, rect[2]))))


def _plan_blocks(center: Cell) -> None:
    """Keep at least two free lots, opening another block of them when they run out."""
    lots = list(_lots())
    if (sum(_free(r, d) for _, r, d in lots) >= 2 and any(big(r) and _free(r, d) for _, r, d in lots)) or len(_blocks) >= 8:
        return
    solid = sites.ground()["solid"]
    used = {c for b in _blocks for c in sites._cells(_outline(b))}
    stands = {(c[0] + dx, c[1] + dz) for c in (*_built, *_plans) if c not in used for dx in (-1, 0, 1) for dz in (-1, 0, 1)} | _rock
    for x, z, columns, *street in sorted(_blocks, key=lambda b: math.dist(b[:2], center)) if _blocks else ():
        if not street:
            continue
        for nx in (x + STEP * columns, x - STEP * STREET):  # the hall goes on, east or west, sharing the end wall
            r = _outline((nx, z, STREET, "street"))
            inner = [c for c in sites._cells(r) if c not in used]
            if all(c in solid and c not in stands for c in inner) and not sites._conflicts(r):
                _blocks.append((nx, z, STREET, "street"))
                return
    taken = stands | {c for b in _blocks for c in sites._cells(_grown(_outline(b), 2))}
    if found := sites.find((STEP * STREET + 1, SIDE + HALL + DEEP), solid, taken, center, tries=40):
        _blocks.append((found[0], found[1], STREET, "street"))


def _grown(r: sites.Rect, by: int) -> sites.Rect:
    return r[0] - by, r[1] - by, r[2] + by, r[3] + by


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
    _used.clear()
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
        if core == name and (spot := user_cell((p["x"], p["z"]), core, int(b.get("rotation") or 0))):
            _used[(p["x"], p["z"])] = core, spot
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
        lots = list(_lots())
        free = [f"- {n}: {'big' if big(r) else 'small'}, inside x={r[0] + 1}..{r[2] - 1}, z={r[1] + 1}..{r[3] - 1}, door x={d[0]},z={d[1]}"
                + (f"; next to {', '.join(near)}" if (near := _beside(r, lots)) else "") for n, r, d in lots if _free(r, d)]
        if free:
            p.append('FREE LOTS, on both sides of a hall: small ones 5x5 inside, big ones 11x7. The action room with {"lot": "'
                     + free[0][2:].split(":")[0] + '", "stuff_def": "WoodLog"} builds one whole; it shares the walls of the rooms next to it, '
                     "which costs less and keeps the base in one piece:\n" + "\n".join(free) + "\n" + _space())
        p.append("DRAWING, north up (# wall, D door, + and d the same but not built yet, b bed, o other furniture, x coming down, "
                 "^ rock, @ colonist, A1 free lot):\n" + _seen["drawing"])
        p.append(GUIDE)
    return "\n".join(p)


def _beside(rect: sites.Rect, lots: list[tuple[str, sites.Rect, Cell]]) -> list[str]:
    """What stands or is ordered in the lots that share a wall with this one: what a room there would be next to."""
    out = []
    for name, r, _ in lots:
        shared = r != rect and (r[0] in (rect[0], rect[2]) or r[2] in (rect[0], rect[2])) and r[1] < rect[3] and rect[1] < r[3]
        if shared and (room := next((x for x in _seen["rooms"] if (r[0] + 1, r[1] + 1) in x["cells"]), None)):
            out.append(f"{name} ({_use_of(room)})")
    return out


def _use_of(room: dict[str, Any]) -> str:
    from rimharness import places  # places reads this module: asked late
    return places.use(room) or "a room for nothing yet"


def _space() -> str:
    stages = re.search(r"stages ([^;|]*)", knowledge.room_stat("Space"))
    return SPACE + (f"; its stages: {stages[1].strip()}." if stages else ".")


# the parts in modules of their own, offered from here as before
from rimharness.layout_review import _way_out, _review, _rows, _door_at, _where, _state_of, _worth, _draw  # noqa: E402
from rimharness.layout_orders import room, locked, _check_research, building, _room_for, _cells_of, demolish, _mark, marked, _cancel, floor  # noqa: E402
