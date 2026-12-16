"""What the ordered buildings still need, and who can get it.

The AI ordered five rooms with wood for a quarter of one and no wall went up. Here every plan is priced with the
game's own costs; what is missing becomes a task for an agent able to get it, until the game shows it is there.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections import Counter
from typing import Any

import httpx

from rimharness import agents, control, engine, knowledge, layout, memory, sites, stock

logger = logging.getLogger("rimharness")
COSTS = {  # without the search index: (amount of a material of choice, fixed parts)
    "Wall": (5, {}), "Door": (25, {}), "Bed": (45, {}), "DoubleBed": (85, {}), "SimpleResearchBench": (75, {"Steel": 25}),
    "Campfire": (0, {"WoodLog": 20}), "TorchLamp": (0, {"WoodLog": 20}), "FueledStove": (0, {"Steel": 80}),
    "WoodPlankFloor": (0, {"WoodLog": 3}), "Concrete": (0, {"Steel": 1}),
}
MATERIALS = (("Woody", "WoodLog"), ("Metallic", "Steel"), ("Stony", "BlocksGranite"), ("Fabric", "Cloth"))
WALLS = re.compile(r"WoodLog|Steel|Blocks")  # what rooms can be made of
SPARE = 150  # about one room

_needs: list[dict[str, Any]] = memory.keep([], "supply._needs")
_planned: list[dict[str, Any]] = memory.keep([], "supply._planned")  # the game's own blueprints and frames, with a newer mod
PLANNED = "/api/v1/map/blueprints"  # a newer RIMAPI
CANCEL = "/api/v1/map/blueprints/cancel"  # the same: the game's cancel button
PLAIN = re.compile(r"Wall|Door|Floor|Tile|Concrete|Carpet|Fence|Sandbag|Barricade")  # many of them is the usual


def cost(name: str) -> tuple[int, str, dict[str, int]]:
    """(amount of a material of choice, the usual one, fixed parts) of one building."""
    facts = " ".join(knowledge.facts([name]))
    if not (found := re.search(r"; cost ([^;]+)", facts)):
        amount, parts = COSTS.get(name, (0, {}))
        return amount, "WoodLog", parts
    choice = re.search(r"(\d+) of stuff \(([^)]*)\)", found[1])
    usual = next((item for kind, item in MATERIALS if choice and kind in choice[2]), "WoodLog")
    return int(choice[1]) if choice else 0, usual, {d: int(n) for d, n in re.findall(r"(\w+) (\d+)(?=,|$)", found[1])}


def bill() -> Counter[str]:
    """Everything the plans not built yet take: the game's own count when the mod tells it."""
    total: Counter[str] = Counter()
    if engine.offers(PLANNED):
        for b in _planned:
            total.update({m["def_name"]: int(m["count"]) for m in b.get("materials_needed") or [] if int(m["count"]) > 0})
        return total
    for (name, stuff), cells in Counter((d, layout.material(c)) for c, d in layout.plans()).items():
        units = math.ceil(cells / math.prod(layout._size(name)))
        amount, usual, parts = cost(name)
        total.update({stuff or usual: amount * units} if amount else {})
        total.update({d: n * units for d, n in parts.items()})
    return total


def _way(item: str, center: tuple[int, int], tables: set[str]) -> tuple[str, str, str]:
    """(action, how to get it, work type)."""
    at = lambda r: f"x1={r[0]},z1={r[1]},x2={r[2]},z2={r[3]}"  # noqa: E731
    if item == "WoodLog":
        wood = sites.trees()
        return "designate_area", (f"designate_area Harvest at {at(wood[0])}, about {wood[1]} trees; a grown one gives some 20"
                                  if wood else "designate_area Harvest on trees farther out: the tool nearest with \"trees\" says "
                                  "where they are, ring by ring"), "PlantCutting"
    if vein := sites.vein(item, center):
        each = 2 if item.startswith("Component") else 40
        return "designate_area", f"designate_area Mine at {at(vein[0])}, {vein[1]} cells of ore; each gives some {each}", "Mining"
    benches = stock.makers(item)
    if tables & set(benches):
        return "craft", f'craft {{"item": "{item}", "count": the missing ones}} at {", ".join(sorted(tables & set(benches)))}', "Crafting"
    if benches:
        return "blueprint", f"it is made at {' or '.join(benches[:3])}: build one first", "Construction"
    return "", "no ore nor workbench gives it here: trade for it, or use another material", ""


def _owner(action: str) -> str:
    """The agent in charge: the one who looks after resources when it can."""
    able = [a.name for a in agents.load() if a.enabled and action in a.actions]
    return min(able, key=lambda n: n != "resource_manager", default="")


def _look(center: tuple[int, int]) -> None:
    tables, stored = None, stock.everything()
    for item, need in bill().most_common():
        row = {"item": item, "need": need, "have": stored[item], "away": stock.away(item), "owner": "", "how": "", "work": ""}
        if row["have"] < need:
            if tables is None:
                tables = {str(t["thing_def"]) for t in stock._tables()}
            action, row["how"], row["work"] = _way(item, center, tables)
            row["owner"] = _owner(action)
        _needs.append(row)


async def survey(state: Any) -> None:
    """Price the plans against the stock, once both are counted."""
    _needs.clear()
    _planned.clear()
    terrain = state.map.terrain
    try:
        if engine.offers(PLANNED):
            _planned.extend(await asyncio.to_thread(engine.game, "GET", PLANNED + "?map_id=0", 20) or [])
        if terrain:
            await asyncio.to_thread(_look, tuple(terrain.colony_center))
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        logger.warning("could not price the plans", exc_info=True)
    control.report("supply", needs=_needs)


def _missing() -> list[dict[str, Any]]:
    return [n for n in _needs if n["have"] < n["need"]]


def task(role: str) -> str:
    """The materials an agent has to get this turn."""
    mine = [n for n in _missing() if n["owner"] == role]
    return ("GET THESE MATERIALS as well: what is ordered waits for them. It is done when the game shows the amount:\n"
            + "\n".join(f"- {n['item']}: {n['have']} of {n['need']}, {n['need'] - n['have']} to go. {n['how']}."
                        for n in mine)) if mine else ""


def planned() -> str:
    """What the game has planned and not finished, by kind: how many, how far along and where."""
    if not _planned:
        return ""
    kinds: dict[str, list[dict[str, Any]]] = {}
    for b in _planned:
        kinds.setdefault(str(b.get("builds")), []).append(b)
    lines = ["PLANNED AND NOT BUILT YET (the game's own list; building starts when somebody with Construction on has the "
             "materials at hand):"]
    for name, bs in sorted(kinds.items(), key=lambda x: -len(x[1])):
        stages = Counter(str(b.get("stage")) for b in bs)
        where = "; ".join(f"x={b['position']['x']},z={b['position']['z']}" + (f" (id {b['id']})" if "id" in b else "")
                          for b in bs[:4]) + (" ..." if len(bs) > 4 else "")
        lines.append(f"- {name} x{len(bs)} ({', '.join(f'{n} {s}' for s, n in stages.items())}) at {where}"
                     + (f". The same thing planned {len(bs)} times: one may be enough" if len(bs) > 1 and not PLAIN.search(name)
                        else ""))
    if engine.offers(CANCEL):
        lines.append("cancel_plan with their ids takes away plans not wanted, as the game's cancel button does; Deconstruct "
                     "is for what is built, not for plans.")
    return "\n".join(lines)


def cancel(params: dict[str, Any]) -> None:
    """Take plans away by id, as the game's cancel button does."""
    ids = params.get("ids") or ([params["id"]] if params.get("id") is not None else [])
    if not isinstance(ids, list) or not ids or not all(str(i).isdigit() for i in ids):
        raise ValueError('cancel_plan needs "ids": the ids PLANNED AND NOT BUILT YET gives')
    if not engine.offers(CANCEL):
        raise ValueError("this version of RIMAPI cannot cancel single plans; demolish takes a whole room away")
    try:
        done = engine.game("POST", CANCEL, 10, {"map_id": 0, "ids": [int(i) for i in ids]}) or {}
    except httpx.HTTPStatusError as e:
        raise ValueError(engine.reason(e)) from e
    gone = {int(i) for i in (done.get("cancelled") if isinstance(done, dict) and "cancelled" in done else ids)}
    for b in [b for b in _planned if int(b.get("id", -1)) in gone]:  # the same turn may place something there next
        _planned.remove(b)
        at = (int(b["position"]["x"]), int(b["position"]["z"]))
        for c in layout.footprint(*at, layout._size(str(b.get("builds") or "")), int(b.get("rotation") or 0)):
            if layout._plans.get(c) == b.get("builds"):
                layout._plans.pop(c)


def text() -> str:
    """The whole account, for who orders buildings and for the chief."""
    if not _needs:
        return planned()
    far = lambda n: f" ({n['away']} of them far away, hauling brings them)" if n["away"] else ""  # noqa: E731
    lines = [x for x in (planned(),) if x] + ["MATERIALS for everything ordered and not built yet:"]
    for n in _needs:
        short = n["have"] < n["need"]
        lines.append(f"- {n['item']}: {n['have']} of {n['need']}{far(n)}" + (", enough." if not short else (
            f" -> {n['need'] - n['have']} TO GET. " + (f"{n['owner']} has it as a task: " if n["owner"] else "") + n["how"]
            + (f". Somebody needs {n['work']}=1" if n["work"] else "") + ".")))
    if _missing():
        need = {n["item"]: n["need"] for n in _needs}
        spare = {d: n - need.get(d, 0) for d, n in stock.everything().items() if WALLS.match(d)}
        plenty = ", ".join(f"{d} ({n} to spare)" for d, n in spare.items() if n >= SPARE)
        lines.append("What is short comes first: finish the room closest to done before ordering more."
                     + (f" New rooms can be made of something else there is plenty of, as stuff_def: {plenty}." if plenty else ""))
    return "\n".join(lines)