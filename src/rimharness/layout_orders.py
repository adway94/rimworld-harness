"""The orders that shape the base: rooms on lots, buildings where they fit, demolishing, marks and floors.

Part of layout.py, which keeps what is known of the base: reach it through layout, never alone.
"""

from __future__ import annotations

import math
import re
from typing import Any

from rimharness import engine, knowledge, layout, sites


def room(params: dict[str, Any]) -> dict[str, Any]:
    """The plan of a closed room: its walls and one door. Doors, furniture and rock already there stay."""
    if lot := str(params.get("lot") or "").strip().upper():
        found = {n: (r, d) for n, r, d in layout._lots()}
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
    edge = layout._edge(rect)
    _mark([c for c in edge if c in layout._leaving], "Remove-all")  # a wall about to come down stays, or it would leave a gap
    layout._unwanted.difference_update(edge)
    closed, doors = layout._walls(planned=True)
    there = layout._to_be()

    def beyond(c: layout.Cell) -> tuple[layout.Cell, layout.Cell]:
        """The cells a door at c joins: the one inside and the one outside."""
        (x, z), (x1, z1, x2, z2) = c, rect
        dx, dz = (x == x2) - (x == x1), (z == z2) - (z == z1)
        return (x - dx, z - dz), (x + dx, z + dz)

    fits = [c for c in edge if not layout._corner(rect, c) and c not in layout._rock and (c in doors or there.get(c, "Wall") == "Wall")
            and beyond(c)[0] not in closed]
    # a neighbor's door that would end up against this wall gets a door here too
    facing = {c for c in fits if c not in there and beyond(c)[1] in doors}
    window = layout._around(((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2))
    outdoors = layout._flood(layout._edge(window), (closed | set(edge)) - doors - facing, window)
    out = [c for c in fits if beyond(c)[1] in outdoors]
    new = set(facing)
    if not any(c in doors or c in facing for c in out) or asked in out:
        best = min(out or fits, key=lambda c: math.dist(c, asked), default=((rect[0] + rect[2]) // 2, rect[1]))
        new |= {best} - doors
    add = {c: "Door" if c in new else "Wall" for c in edge if c in new or (c not in there and c not in layout._rock)}
    if not add:
        raise ValueError(f"{lot or 'that room'} stands or is ordered, nothing to add: furnish makes it a kitchen, a bedroom or any other")
    stuff = str(params.get("stuff_def") or "WoodLog")
    layout._plans.update(add)
    layout._stuff.update(dict.fromkeys(add, stuff))
    layout._save()
    return {
        "map_id": int(params.get("map_id", 0)), "position": {"x": rect[0], "y": 0, "z": rect[1]},
        "blueprint": {"width": rect[2] - rect[0] + 1, "height": rect[3] - rect[1] + 1, "floors": [], "buildings": [
            {"def_name": d, "stuff_def_name": stuff, "rel_x": c[0] - rect[0], "rel_z": c[1] - rect[1], "rotation": 0}
            for c, d in add.items()]},
        "clear_obstacles": True}


def locked(name: str) -> list[str]:
    """The research a building or floor still waits for: the game leaves it out of its build menu until then."""
    needs = re.search(r"requires research ([^;]+)", " ".join(knowledge.facts([name])))
    return [x for x in needs[1].split(", ") if x not in layout._researched[0]] if needs and layout._researched else []


def _check_research(name: str) -> None:
    if missing := locked(name):
        raise ValueError(f"{name} can't be built yet, it needs the research {' and '.join(missing)} (research_target)")


SIDES = tuple(f"its user stands {s} of it" for s in ("south", "west", "north", "east"))  # rotation 0 to 3, as the game turns a building


def building(params: dict[str, Any]) -> None:
    """Check a single building the way the game's own build menu does, because the mod skips it."""
    name, at = str(params.get("def_name") or "Wall"), (int(params["x"]), int(params["z"]))
    _check_research(name)
    turn = int(params.get("rotation") or 0)
    if turn % 90 == 0 and turn:  # the model often writes degrees; the game counts quarter turns, and 180 would be 0
        turn = params["rotation"] = turn // 90 % 4
    size = layout._size(name)
    cells, there = layout.footprint(*at, size, turn), layout._to_be()
    if not layout.IN_WALLS.search(name):
        for c in cells:
            if c in there and not re.search(r"Conduit", there[c]):
                free = _room_for(at, size, turn)
                raise ValueError(f"{name} does not fit at x={at[0]},z={at[1]}: {there[c]} is at x={c[0]},z={c[1]}" + (
                    f". Free spot: x={free[0]},z={free[1]}, rotation {turn}" if free else ", and there is no room around it"))
    if (spot := layout.user_cell(at, name, turn)) and (what := layout.blocked(spot)):
        turns = [r for r in range(4) if r != turn and (s := layout.user_cell(at, name, r)) and not layout.blocked(s, cells)
                 and not any(c in there for c in layout.footprint(*at, size, r))]
        raise ValueError(f"{name} at x={at[0]},z={at[1]} would be used from x={spot[0]},z={spot[1]}, where {what} is: the game's "
                         "build menu does not allow it" + (f". With rotation {turns[0]} ({SIDES[turns[0]]}) that cell is free" if turns else
                                                            ". Place it where the cell in front of it is free"))
    if layout._barrier(name) or not layout.IN_WALLS.search(name):
        layout._plans.update(dict.fromkeys(cells, name))
        layout._leaving.difference_update(cells)
        layout._unwanted.difference_update(cells)
        layout._stuff.update(dict.fromkeys(cells, str(params.get("stuff_def") or "")))
        layout._save()


def _room_for(at: layout.Cell, size: tuple[int, int], turn: int) -> layout.Cell | None:
    """The nearest place for a building in the same room, leaving the doors free."""
    closed, doors = layout._walls(planned=True)
    taken = layout._built.keys() | layout._plans.keys() | layout._rock | {n for d in doors for n in layout._sides(d)}
    inside = next((r["cells"] for r in layout._seen["rooms"] if at in r["cells"]), None)
    if inside is None:  # the order fell on a wall: any room next to it
        inside = next((r["cells"] for r in layout._seen["rooms"] if set(layout._sides(at)) & r["cells"]), None)
    spots = [c for c in sites._cells((at[0] - 6, at[1] - 6, at[0] + 6, at[1] + 6))
             if all(i not in taken and (inside is None or i in inside) for i in layout.footprint(*c, size, turn))]
    return min(spots, key=lambda c: math.dist(c, at), default=None)


def _cells_of(params: dict[str, Any]) -> tuple[str, set[layout.Cell]]:
    """The inside of the room or lot an order names."""
    name = str(params.get("room") or params.get("lot") or "").strip().upper()
    if found := next((r for r in layout._seen["rooms"] if r["name"] == name), None):
        return name, found["cells"]
    for n, r, _ in layout._lots():
        if n == name:
            return name, set(sites._cells((r[0] + 1, r[1] + 1, r[2] - 1, r[3] - 1)))
    raise ValueError(f"there is no room {name or '(none given)'}. Rooms: {', '.join(r['name'] for r in layout._seen['rooms']) or 'none'}")


def demolish(params: dict[str, Any]) -> None:
    """Take a room away: only the walls no other room needs. The furniture stays where it is."""
    name, cells = _cells_of(params)
    around = {(c[0] + dx, c[1] + dz) for c in cells for dx in (-1, 0, 1) for dz in (-1, 0, 1)} - cells
    others = set().union(*(r["cells"] for r in layout._seen["rooms"] if not r["cells"] & cells))
    mine = {c for c in around if not any((c[0] + dx, c[1] + dz) in others for dx in (-1, 0, 1) for dz in (-1, 0, 1))}
    standing = [c for c in mine if layout._barrier(layout._built.get(c, ""))]
    _mark(sorted(standing), "Deconstruct")
    ordered = [c for c in mine if c in layout._plans and c not in layout._built]
    layout._unwanted.update(c for c in ordered if not _cancel(c))
    if not standing and not ordered:
        raise ValueError(f"every wall of {name} is shared with another room, or there is nothing to remove")
    layout._seen["rooms"] = [r for r in layout._seen["rooms"] if not r["cells"] & cells]  # its neighbor may go this same turn
    layout._save()


def _mark(cells: list[layout.Cell], order: str) -> None:
    """Mark walls to come down, or take the mark away."""
    for x, z in cells:
        at = {"x": x, "y": 0, "z": z}
        engine.game("POST", "/api/v1/order/designate/area", 10, {"map_id": 0, "type": order, "point_a": at, "point_b": at})
    marked({"type": order}, set(cells))


def marked(params: dict[str, Any], cells: set[layout.Cell] | None = None) -> None:
    """Remember an order on an area that brings walls down: the game does not tell which ones are marked."""
    kind = str(params.get("type") or "").lower()
    if kind not in ("deconstruct", "remove-all"):
        return
    if cells is None:
        x, z = int(params.get("x1", params.get("x", 0))), int(params.get("z1", params.get("z", 0)))
        x2, z2 = int(params.get("x2", x)), int(params.get("z2", z))
        cells = set(sites._cells((min(x, x2), min(z, z2), max(x, x2), max(z, z2))))
    if kind == "deconstruct":
        layout._leaving.update(c for c in cells if layout._barrier(layout._built.get(c, "")))
    else:
        layout._leaving.difference_update(cells)
    layout._save()


def _cancel(c: layout.Cell) -> bool:
    """Erase a plan. The mod erases all there is on the cell, people included: only where there is nothing else."""
    there = layout._things_at(c)
    if not any(n.startswith((layout.PLAN, "Frame_")) for n in there) or any(
            "Tree" in n or not n.startswith((layout.PLAN, "Frame_", "Plant_", "Filth")) for n in there):
        return False
    at = {"x": c[0], "y": 0, "z": c[1]}
    engine.game("POST", "/api/v1/map/destroy/rect", 10, {"map_id": 0, "point_a": at, "point_b": at})
    layout._plans.pop(c, None)
    return True


def floor(params: dict[str, Any]) -> None:
    """Order a floor for a whole room."""
    name, cells = _cells_of(params)
    kind = str(params.get("def_name") or "WoodPlankFloor")
    _check_research(kind)
    todo = sorted(cells - layout._floors - layout._rock - layout._laying.keys())
    if not todo:
        raise ValueError(f"{name} has a floor already, laid or ordered")
    engine.game("POST", "/api/v1/builder/blueprint", 15, {
        "map_id": 0, "position": {"x": 0, "y": 0, "z": 0}, "clear_obstacles": True,
        "blueprint": {"width": 1, "height": 1, "buildings": [],
                      "floors": [{"def_name": kind, "rel_x": x, "rel_z": z} for x, z in todo]}})
    if not any(n == layout.PLAN + kind for n in layout._things_at(todo[0])):  # the mod skips what it does not know, without a word
        raise ValueError(f"the game did not take {kind} as a floor; try WoodPlankFloor or Concrete")
    layout._laying.update(dict.fromkeys(todo, kind))
    layout._save()
