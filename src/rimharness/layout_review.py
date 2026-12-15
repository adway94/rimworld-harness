"""The base reviewed room by room (closed, with a door, a way out, what it is worth) and drawn for the agents.

Part of layout.py, which keeps what is known of the base: reach it through layout, never alone.
"""

from __future__ import annotations

import itertools
import math
import re
from collections import Counter
from typing import Any

from rimharness import layout, sites


def _way_out(inside: set[layout.Cell], reached: set[layout.Cell], closed: set[layout.Cell]) -> layout.Cell | None:
    """The wall cell where a door would join a closed place with the outside."""
    cx, cz = (sum(c[i] for c in inside) / len(inside) for i in (0, 1))
    good = []
    for c in {n for i in inside for n in layout._sides(i)} & closed - layout._rock:
        for a, b in (((c[0] - 1, c[1]), (c[0] + 1, c[1])), ((c[0], c[1] - 1), (c[0], c[1] + 1))):
            if (a in inside and b in reached) or (b in inside and a in reached):
                good.append((math.dist(c, (cx, cz)), c))
    return min(good)[1] if good else None


def _review(center: layout.Cell) -> None:
    """Every room there is or will be, and what is wrong with the base."""
    window = layout._around(center)
    closed, doors = layout._walls(planned=True)
    rim = layout._edge(window)
    outside = layout._flood(rim, closed | doors, window)
    reached = layout._flood(rim, closed, window)
    names = {(r[0] + 1, r[1] + 1, r[2] - 1, r[3] - 1): n for n, r, _ in layout._lots()}
    everything, rooms, problems = layout._to_be(), [], []
    left = {n for c in (*(c for c in closed if c not in layout._rock), *doors) for n in layout._sides(c)} - closed - doors - outside
    left &= set(sites._cells(window))
    while left:
        cells = layout._flood([left.pop()], closed | doors, window)
        left -= cells
        border = {n for c in cells for n in layout._sides(c)} - cells
        ring = {(c[0] + dx, c[1] + dz) for c in cells for dx in (-1, 0, 1) for dz in (-1, 0, 1)} - cells
        box = (min(c[0] for c in cells), min(c[1] for c in cells), max(c[0] for c in cells), max(c[1] for c in cells))
        if len(cells) < 2:
            continue  # the gap between two walls
        things = Counter(everything[c] for c in cells if c in everything)
        things = Counter({d: max(1, n // math.prod(layout._size(d))) for d, n in things.items()})
        room = {"name": names.get(box, f"R{box[0]}-{box[1]}"), "box": box, "ring": ring, "cells": cells, "things": things, "missing": sorted(ring & layout._plans.keys()),
                "doors": sorted(border & doors), "size": len(cells)}
        rooms.append(room)
        if not cells & reached and not cells & set(layout._people.values()):  # people shut in are told apart below
            fix = _way_out(cells, reached, closed)
            problems.append(f"{_where(room)} has no way in, not even once it is finished: " + _door_at(fix))
    rooms.sort(key=lambda r: ("-" in r["name"], r["name"]))
    useful = set().union(*(r["ring"] for r in rooms))
    loose = {c for c, d in everything.items() if d == "Wall" and math.dist(c, center) <= layout.NEAR / 2} - useful

    now_closed, _ = layout._walls(planned=False)
    now = layout._flood(rim, now_closed, window)
    for name, c in layout._people.items():
        if c in now or c in now_closed or not (window[0] < c[0] < window[2] and window[1] < c[1] < window[3]):
            continue
        cage = layout._flood([c], now_closed, window)
        border = {n for i in cage for n in layout._sides(i)}
        soon = [d for d in sorted(border) if layout.DOOR.search(layout._plans.get(d, ""))]
        problems.insert(0, f"{name} IS SHUT IN at x={c[0]},z={c[1]} and will starve: " + (
            f"the door ordered at x={soon[0][0]},z={soon[0][1]} lets them out, Construction=1 for them." if soon
            else _door_at(_way_out(cage, now, now_closed)) + " Construction=1 for them."))
    for at, (name, spot) in layout._used.items():
        if what := layout.blocked(spot):
            problems.append(f"{name} at x={at[0]},z={at[1]} cannot be used: whoever uses it stands at x={spot[0]},z={spot[1]}, "
                            f"where {what} is. Deconstruct it and build it again turned, or elsewhere, with that cell free")
    layout._seen.update(rooms=rooms, problems=problems, drawing=_draw(center), loose=_rows(loose))


def _rows(cells: set[layout.Cell]) -> list[str]:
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


def _door_at(c: layout.Cell | None) -> str:
    return (f"blueprint Door at x={c[0]},z={c[1]}; it takes the place of the wall there." if c
            else "designate_area Deconstruct on one of its walls.")


def _where(room: dict[str, Any]) -> str:
    b = room["box"]
    w, h = b[2] - b[0] + 1, b[3] - b[1] + 1  # worked out here: the agents did it by hand hundreds of times a night
    return f"{room['name']} (inside x={b[0]}..{b[2]}, z={b[1]}..{b[3]}: {w}x{h}, {len(room['cells'])} cells)"


def _state_of(room: dict[str, Any]) -> str:
    """One room against the minimum: closed, with a door, lit and with something in it."""
    waiting = {d for c, d in layout._plans.items() if c in room["cells"]} - {d for c, d in layout._built.items() if c in room["cells"]}
    things = ", ".join((f"{d} x{n}" if n > 1 else d) + (" (ordered, not built)" if d in waiting else "")
                       for d, n in sorted(room["things"].items()))
    lacks = []
    if room["missing"]:
        lacks.append(f"walls or doors still to build: {len(room['missing'])}")
    if not room["doors"]:
        lacks.append("no door")
    lights = [d for d in room["things"] if layout.LIGHT.search(d)]
    if not lights:
        lacks.append("no light (TorchLamp needs no power)")
    elif all("Standing" in d for d in lights) and not any(layout.POWER.search(d) for d in layout._built.values()):
        lacks.append("its lamp has no power")
    if room["size"] < 9:
        lacks.append(f"only {room['size']} cells, tight")
    if laying := room["cells"] & layout._laying.keys():
        lacks.append(f"its floor, ordered, {len(laying)} cells to go")
    elif not lacks and not room["cells"] <= layout._floors:
        lacks.append("a floor")
    return (f"- {_where(room)}: {things or 'empty'}. " + ("To do: " + "; ".join(lacks) if lacks else "Complete") + "."
            + _worth(room))


def _worth(room: dict[str, Any]) -> str:
    """What the colony would lose without a room, or why it could go."""
    def elsewhere(kind: re.Pattern[str]) -> bool:
        return any(kind.search(d) and c not in room["cells"] for c, d in layout._built.items())

    here = {layout._built[c] for c in room["cells"] if c in layout._built}
    if any(layout.COOKS.search(d) for d in here) and not elsewhere(layout.COOKS):
        return " KEEP: the only place to cook."
    if beds := sum(n for d, n in room["things"].items() if "Bed" in d and d in here):
        return f" In use: {beds} bed{'s' * (beds > 1)}."
    if here:
        return " In use."
    if not room["ring"] & layout._built.keys():
        return " Not started: demolish cancels it."
    return " It could go: nothing in it." if room["size"] < 9 else ""


def _draw(center: layout.Cell) -> str:
    """The base from above, north up."""
    cells = {**layout._built, **layout._plans}
    shown = [c for c in (*cells, *layout.reserved()) if math.dist(c, center) <= layout.NEAR]
    if not shown:
        return ""
    x1, x2 = min(c[0] for c in shown) - 1, max(c[0] for c in shown) + 1
    z1, z2 = min(c[1] for c in shown) - 1, max(c[1] for c in shown) + 1
    grid = {c: "^" for c in layout._rock}
    for name, rect, door in layout._lots():
        if layout._free(rect, door):
            grid |= {(rect[0] + 2 + i, rect[1] + 3): ch for i, ch in enumerate(name)}
    for c, d in cells.items():
        mark = "#" if d == "Wall" else "D" if layout.DOOR.search(d) else "b" if "Bed" in d or d == "SleepingSpot" else "o"
        grid[c] = {"#": "+", "D": "d"}.get(mark, mark) if c in layout._plans else mark
    grid |= dict.fromkeys(layout._leaving, "x") | dict.fromkeys(layout._people.values(), "@")
    ruler = "".join(str(x // 10 % 10) if x % 10 == 0 else " " for x in range(x1, x2 + 1))
    return "\n".join([
        f"x from {x1} to {x2}; the digits on top mark x = {x1 + -x1 % 10}, {x1 + -x1 % 10 + 10}...", f"     {ruler}",
        *(f"{z:>4} " + "".join(grid.get((x, z), ".") for x in range(x1, x2 + 1)) for z in range(z2, z1 - 1, -1))])
