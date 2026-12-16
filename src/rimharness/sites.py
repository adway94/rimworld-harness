"""Where to build, farm and cut wood, worked out again every turn.

RLE picks its sites once, all on top of each other, and never looks again: the AI built its house on the only
farm site it was ever given. This replaces those lines of the map summary with places that are free now.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from typing import Any

import httpx

from rimharness import engine, knowledge, memory

logger = logging.getLogger("rimharness")
REACH = 60  # cells from the colony center
SPECIAL_TREES = {"Plant_TreeAnima", "Plant_TreeGauranlen", "Plant_TreePolux", "Plant_TreeHarbinger"}
Rect = tuple[int, int, int, int]  # x1, z1, x2, z2, all included

_ground: dict[str, Any] = memory.keep({}, "sites._ground")  # the terrain does not change during a run
_lines: list[str] = memory.keep([], "sites._lines")
_trees: list[tuple[Rect, int]] = memory.keep([], "sites._trees")  # where to cut wood this turn
ORES = {"ComponentIndustrial": "componentsindustrial"}  # named in their own way inside the rock


def _cells(r: Rect) -> Iterable[tuple[int, int]]:
    return ((x, z) for x in range(r[0], r[2] + 1) for z in range(r[1], r[3] + 1))


def ground() -> dict[str, Any]:
    """{"width", "height", "solid": cells to build on, "soil": cells to farm}."""
    if not _ground:
        d = engine.game("GET", "/api/v1/map/terrain?map_id=0", 20)
        width, solid, soil, i = int(d["width"]), set(), set(), 0
        kinds = []
        for name in (str(p).lower() for p in d["palette"]):
            fertile = name == "soil" or "rich" in name
            wet = any(w in name for w in ("water", "marsh", "mud"))
            kinds.append((not wet and "rough" not in name, fertile))
        runs = d["grid"]
        for count, kind in zip(runs[::2], runs[1::2], strict=False):
            if kinds[kind][0]:
                cells = [(n % width, n // width) for n in range(i, i + count)]
                solid.update(cells)
                if kinds[kind][1]:
                    soil.update(cells)
            i += count
        _ground.update(width=width, height=int(d["height"]), solid=solid, soil=soil)
    return _ground


def _built() -> set[tuple[int, int]]:
    """Cells taken by buildings, with one more around them to walk."""
    out: set[tuple[int, int]] = set()
    for b in engine.game("GET", "/api/v1/map/buildings?map_id=0", 15) or []:
        p, size = b["position"], b.get("size") or {}
        reach = max(int(size.get("x", 1)), int(size.get("z", 1))) // 2 + 1
        out.update(_cells((p["x"] - reach, p["z"] - reach, p["x"] + reach, p["z"] + reach)))
    return out


def _conflicts(r: Rect) -> set[tuple[int, int]]:
    """Cells of a rectangle the game says are taken: buildings, ore, or a zone of any kind."""
    d = engine.game("POST", "/api/v1/builder/check-zone", 10, {
        "map_id": 0, "point_a": {"x": r[0], "y": 0, "z": r[1]}, "point_b": {"x": r[2], "y": 0, "z": r[3]}}) or {}
    issues = d.get("issues") or {}
    return {(c["x"], c["z"]) for kind in ("buildings", "ores", "zones") for c in issues.get(kind) or []}


def find(size: int | tuple[int, int], good: set[tuple[int, int]], taken: set[tuple[int, int]], center: tuple[int, int],
         tries: int = 12) -> Rect | None:
    """The free rectangle nearest to the center. What the game reports in the way is added to `taken`."""
    (w, h), (cx, cz) = size if isinstance(size, tuple) else (size, size), center
    spots = sorted(((dx * dx + dz * dz, cx + dx - w // 2, cz + dz - h // 2)
                    for dx in range(-REACH, REACH + 1) for dz in range(-REACH, REACH + 1)))
    asked = 0
    for _, x, z in spots:
        r = (x, z, x + w - 1, z + h - 1)
        if all(c in good and c not in taken for c in _cells(r)):
            if not (found := _conflicts(r)):
                return r
            taken |= found
            asked += 1
            if asked == tries:
                break
    return None


def woods(center: tuple[int, int], size: int = 12) -> tuple[Rect, int] | None:
    """The square with the most trees for its distance, and how many it has."""
    return _densest(tree_cells(), center, size, 42, 3)


def _densest(cells: set[tuple[int, int]], center: tuple[int, int], size: int, reach: int, least: int) -> tuple[Rect, int] | None:
    """The square with the most of those cells for its distance, and how many it has."""
    best: tuple[float, Rect, int] | None = None
    for dx in range(-reach, reach + 1, 4):
        for dz in range(-reach, reach + 1, 4):
            x, z = center[0] + dx - size // 2, center[1] + dz - size // 2
            r = (x, z, x + size - 1, z + size - 1)
            n = sum(c in cells for c in _cells(r))
            score = n - 0.25 * (dx * dx + dz * dz) ** 0.5
            if n >= least and (best is None or score > best[0]):
                best = score, r, n
    return (best[1], best[2]) if best else None


def trees() -> tuple[Rect, int] | None:
    """Where the survey of this turn found the most trees."""
    return _trees[0] if _trees else None


def tree_cells() -> set[tuple[int, int]]:
    """Every tree a colonist may cut, but the special ones."""
    return {(p["position"]["x"], p["position"]["z"]) for p in engine.game("GET", "/api/v1/map/plants?map_id=0", 30) or []
            if "Tree" in str(p.get("def_name")) and p["def_name"] not in SPECIAL_TREES}


def ore_cells(item: str) -> set[tuple[int, int]] | None:
    """The cells of an ore a miner can walk up to; None when the map has no such ore."""
    ore = engine.game("GET", "/api/v1/map/ore?map_id=0", 20) or {}
    width, kinds = int(ore.get("map_width") or 1), ore.get("ores") or {}
    cells = {k: {(i % width, i // width) for i in o["cells"]} for k, o in kinds.items()}
    wanted = "mineable" + ORES.get(item, item.lower())
    mine = next((c for k, c in cells.items() if k.replace("_", "").lower() == wanted), None)
    if mine is None:
        return None
    rock = set().union(*cells.values())
    return {(x, z) for x, z in mine if not {(x + 1, z), (x - 1, z), (x, z + 1), (x, z - 1)} <= rock}


def vein(item: str, center: tuple[int, int]) -> tuple[Rect, int] | None:
    """The best place to mine an item among the ore a miner can walk up to."""
    ore = engine.game("GET", "/api/v1/map/ore?map_id=0", 20) or {}
    width, kinds = int(ore.get("map_width") or 1), ore.get("ores") or {}
    cells = {k: {(i % width, i // width) for i in o["cells"]} for k, o in kinds.items()}
    wanted = "mineable" + ORES.get(item, item.lower())
    mine = next((c for k, c in cells.items() if k.replace("_", "").lower() == wanted), set())
    rock = set().union(*cells.values())
    open_ = {(x, z) for x, z in mine if not {(x + 1, z), (x - 1, z), (x, z + 1), (x, z - 1)} <= rock}
    found = _densest(open_, center, 8, 100, 1)
    return (found[0], sum(c in mine for c in _cells(found[0]))) if found else None


def _look(center: tuple[int, int], reserved: set[tuple[int, int]] = frozenset(), lots: list[str] | None = None) -> list[str]:  # type: ignore[assignment]
    g, taken = ground(), _built() | reserved
    at = lambda r: f"x1={r[0]},z1={r[1]},x2={r[2]},z2={r[3]}"  # noqa: E731
    out = []
    if lots:
        out.append(f"ROOMS go in the lots of the BASE PLAN. Free now: {', '.join(lots)}.")
    elif shelter := find(7, g["solid"], taken, center):
        taken.update(_cells((shelter[0] - 1, shelter[1] - 1, shelter[2] + 1, shelter[3] + 1)))
        out.append(f"SHELTER SITE (free ground for another building): {at(shelter)}.")
    farm = next((f for size in (8, 6, 5) if (f := find(size, g["soil"], taken, center))), None)
    if farm:
        taken.update(_cells(farm))
        out.append(f"FARM SITE (free fertile soil, checked this turn, for when another field is needed: see FIELDS NOW): {at(farm)}.")
    else:
        out.append("FARM SITE: no free fertile soil near the base.")
    if stock := find(5, g["solid"], taken, center):
        out.append(f"STOCKPILE SITE (free ground, for when another stockpile is needed: see STOCKPILES NOW): {at(stock)}.")
    wood = woods(center)
    _trees[:] = [wood] if wood else []
    if wood:
        out.append(f"TREES (the source of WoodLog): designate_area type=Harvest at {at(wood[0])}, about {wood[1]} trees. "
                   "Colonists with PlantCutting cut them. Mine never gives wood.")
    return out


EATS = 1.6  # nutrition an adult eats a day: the game's BaseFoodFallPerTick times a day's ticks


def _harvest(crop: str) -> tuple[str, float]:
    """(what a crop gives, its nutrition) from the game's data."""
    gives = next((f.split("gives ", 1)[1].split(";", 1)[0].strip() for f in knowledge.facts([crop]) if "gives " in f), "")
    food = next((f for f in knowledge.facts([gives]) if gives and " nutrition " in f), "")
    return gives, float(food.split(" nutrition ", 1)[1].split(",", 1)[0]) if food else 0.0


def _fields(people: int) -> list[str]:
    """The fields and stockpiles there are, with what the fields will give: before the AI makes yet another."""
    zones = (engine.game("GET", "/api/v1/map/zones?map_id=0", 10) or {}).get("zones") or []
    crops: dict[str, dict[str, Any]] = {}
    for z in (z for z in zones if z.get("type") == "Zone_Growing"):
        d = engine.game("GET", f"/api/v1/map/zone/growing?map_id=0&zone_id={z['id']}", 10) or {}
        c = crops.setdefault(str(d.get("plant_def_name") or "nothing set"),
                             {"fields": 0, "cells": 0, "plants": 0, "yield": 0, "grown": [], "where": []})
        c["fields"] += 1
        c["where"].append(_zone_at(z))
        c["cells"] += int(z.get("cells_count") or 0)
        c["plants"] += int(d.get("plant_count") or 0)
        c["yield"] += int(d.get("expected_yield") or 0)
        c["grown"].append(float(d.get("growth_progress") or 0))
    out = []
    if crops:
        food, parts = 0.0, []
        for crop, c in sorted(crops.items(), key=lambda x: -x[1]["cells"]):
            gives, each = _harvest(crop)
            food += c["yield"] * each
            parts.append(f"{crop}: {c['fields']} fields, {c['cells']} cells, {c['plants']} plants, {sum(c['grown']) / len(c['grown']):.0%} "
                         f"grown on average, harvest about {c['yield']} {gives or 'of it'} ({', '.join(c['where'])})")
        from rimharness import chief  # chief reads the map through this module
        growers = [p["name"] for p in chief._care if not p["down"] and chief._last_work.get(p["id"], {}).get("Growing", 0) > 0]
        out.append(f"FIELDS NOW ({sum(c['fields'] for c in crops.values())} growing zones, the game's counts): " + "; ".join(parts)
                   + f". All of it is about {food:.0f} nutrition when harvested; {people} colonists eat about {people * EATS:.1f} a day, "
                   f"so it feeds them about {food / max(1, people * EATS):.0f} days. Every field is sown and harvested by somebody on "
                   f"Growing: {', '.join(growers) or 'nobody now'}.")
    piles = [z for z in zones if z.get("type") == "Zone_Stockpile"]
    if piles:
        out.append(f"STOCKPILES NOW ({len(piles)} zones, {sum(int(z.get('cells_count') or 0) for z in piles)} cells): "
                   + "; ".join(f"{z.get('label')} {_zone_at(z)}" + (f", {z['roofed_cells']} roofed" if "roofed_cells" in z else "")
                               for z in piles[:20]) + (" ..." if len(piles) > 20 else "")
                   + ". remove_zone takes a zone away by its id: what lies or grows there stays. GOING BAD says what lies out.")
    return out


def _zone_at(z: dict[str, Any]) -> str:
    """A zone's id, size and place: what remove_zone and the agents need to tell zones apart."""
    lo, hi = z.get("min"), z.get("max")
    return f"id {z.get('id')}, {z.get('cells_count')} cells" + (f" at x={lo['x']}..{hi['x']},z={lo['z']}..{hi['z']}" if lo and hi else "")


REMOVE = "/api/v1/map/zone/remove"  # a newer RIMAPI: any zone; 2.0 deletes stockpiles only


def remove_zone(params: dict[str, Any]) -> None:
    """Take a zone away as the game's delete-zone tool does."""
    wanted = str(params.get("zone") or params.get("zone_id") or params.get("id") or "").strip()
    zones = (engine.game("GET", "/api/v1/map/zones?map_id=0", 10) or {}).get("zones") or []
    zone = next((z for z in zones if wanted and wanted.lower() in (str(z.get("id")), str(z.get("label") or "").lower())), None)
    if zone is None:
        raise ValueError(f"no zone {wanted or '(none given)'}: remove_zone needs \"zone\", an id from FIELDS NOW or STOCKPILES NOW")
    try:
        if engine.offers(REMOVE):
            engine.game("POST", REMOVE, 10, {"map_id": 0, "zone_id": int(zone["id"])})
        elif zone.get("type") == "Zone_Stockpile":
            engine.game("DELETE", f"/api/v1/map/zone/stockpile/delete?zone_id={zone['id']}", 10)
        else:
            raise ValueError("this version of RIMAPI takes away only stockpiles, not growing zones")
    except httpx.HTTPStatusError as e:
        raise ValueError(engine.reason(e)) from e


async def survey(state: Any, reserved: set[tuple[int, int]], lots: list[str]) -> None:
    """Look at the map before the agents think. On any problem RLE's own sites stay."""
    terrain = state.map.terrain
    try:
        _lines[:] = await asyncio.to_thread(_look, tuple(terrain.colony_center), reserved, lots) if terrain else []
        _lines.extend(await asyncio.to_thread(_fields, max(1, len(state.colonists))))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
        logger.warning("could not survey the map", exc_info=True)
        _lines.clear()


def place(summary: str | None) -> str | None:
    """RLE's map summary with today's sites in place of its own."""
    if not summary or not _lines:
        return summary
    kept = [x for x in summary.splitlines() if not x.startswith(("SHELTER SITE", "FARM SITE", "STOCKPILE SITE"))]
    return "\n".join([kept[0], *_lines, *kept[1:]] if kept else _lines)


def _crop(zone: Any) -> Any:
    try:
        told = engine.game("GET", f"/api/v1/map/zone/growing?map_id=0&zone_id={zone.zone_id}", 10)
        return zone.model_copy(update={"plant_def": told["plant_def_name"]})
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return zone


async def crops(state: Any) -> Any:
    """The state with what each field grows. The list of zones leaves it out, and the AI made the same field again."""
    zones = [await asyncio.to_thread(_crop, z) if "growing" in z.zone_type.lower() and not z.plant_def else z
             for z in state.map.zones]
    return state.model_copy(update={"map": state.map.model_copy(update={"zones": zones})})
