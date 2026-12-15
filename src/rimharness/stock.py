"""What the colony has, how much of it is worth keeping, and orders to make more.

RLE counts only what lies in a stockpile and reports the colony's wealth as silver, so the AI played believing
it was poor. Colonists use anything near the base that is not forbidden, and that is what is counted here.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import Counter
from typing import Any

import httpx

from rimharness import engine, memory
from rimharness.sites import REACH

logger = logging.getLogger("rimharness")
JUNK = ("Plant_", "Filth", "Chunk", "Corpse_", "Mineable")
TABLES = 12  # workbenches described to the agents
RESERVES = {"meals": "meals ready to eat", "medicine": "medicine"}  # groups; anything else is a def name
RAW = ("Raw", "Meat_", "Egg", "Milk")  # food to cook, or to eat raw when there is nothing else

_stock: list[str] = memory.keep([], "stock._stock")
_benches: list[str] = memory.keep([], "stock._benches")
_have: Counter[str] = memory.keep(Counter(), "stock._have")
_away: Counter[str] = memory.keep(Counter(), "stock._away")


def _ask(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    """Like engine.game, but a refusal raises with the game's own reason."""
    r = httpx.request(method, engine.GAME + path, timeout=15, trust_env=False, json=body)
    try:
        d = r.json()
    except ValueError:
        d = {}
    if r.is_error or not isinstance(d, dict) or d.get("success") is False:
        errors = d.get("errors") if isinstance(d, dict) else None
        raise ValueError(str(errors[0]) if errors else f"the game answered {r.status_code}")
    return d.get("data")


# ---------------------------------------------------------------- counting

def count(center: tuple[int, int] | None = None) -> tuple[Counter[str], Counter[str]]:
    """(near, far): items colonists may use, by def name. Forbidden ones are left out."""
    near: Counter[str] = Counter()
    far: Counter[str] = Counter()
    for t in _ask("GET", "/api/v1/map/things?map_id=0") or []:
        name = str(t.get("def_name") or "")
        if name and not t.get("is_forbidden") and not name.startswith(JUNK):
            p = t.get("position") or {}
            close = center is None or math.dist(center, (p.get("x", 0), p.get("z", 0))) <= REACH
            (near if close else far)[name] += int(t.get("stack_count") or 1)
    return near, far


def available(item: str) -> int:
    """How many of an item there are on the map for colonists to use."""
    return {k.lower(): n for k, n in count()[0].items()}.get(item.lower(), 0)


def _group(name: str, have: Counter[str]) -> int:
    if name == "meals":
        return sum(n for k, n in have.items() if k.startswith("Meal"))
    return sum(n for k, n in have.items() if k.startswith("Medicine")) if name == "medicine" else have[name]


def _reserve_lines(near: Counter[str], far: Counter[str], people: int) -> list[str]:
    lines = [f"STOCK near the base, stored or lying around, and a suggested reserve for {people} colonists:"]
    for name, each in engine.load_config()["reserve"].items():
        have, keep = _group(name, near), math.ceil(each * people)
        away = _group(name, far)
        lines.append(f"- {RESERVES.get(name, name)}: {have}, reserve {keep}{' -> LOW' if have < keep else ''}"
                     + (f" ({away} more far away)" if away else ""))
        if name == "meals":
            raw = Counter({k: n for k, n in near.items() if k.startswith(RAW)})
            lines.append(f"- raw food to cook (eaten raw it upsets them): {sum(raw.values())}"
                         + (f" ({', '.join(f'{k} {n}' for k, n in raw.most_common(4))})" if raw else ""))
    lines.append("Above the reserve, use it freely. Below it, make, gather or grow more. If it is urgent (wounded, "
                 "hunger, an attack, what the player asks), use the reserve and refill it afterwards. This is a guide: "
                 "you decide.")
    return lines


# ---------------------------------------------------------------- workbenches

def _tables() -> list[dict[str, Any]]:
    return _ask("GET", "/api/v1/map/work-tables?map_id=0") or []


def _recipes(table: int) -> list[dict[str, Any]]:
    return _ask("GET", f"/api/v1/buildings/recipes?building_id={table}&only_researched=true") or []


def _bills(table: int) -> list[dict[str, Any]]:
    return _ask("GET", f"/api/v1/buildings/bills?building_id={table}") or []


def _products(recipe: dict[str, Any]) -> list[str]:
    return [str(p["thing_def"]) for p in recipe.get("products") or []] or [str(recipe["def_name"])]


def _bench_lines() -> list[str]:
    lines = []
    for t in _tables()[:TABLES]:
        makes = list(dict.fromkeys(p for r in _recipes(t["id"]) for p in _products(r)))
        orders = [f"{b['recipe_def_name']} " + (f"keep {b['target_count']}" if b["repeat_mode"] == "TargetCount" else
                                                f"x{b['repeat_count']}" if b["repeat_mode"] == "RepeatCount" else "always")
                  for b in _bills(t["id"])]
        lines.append(f"- {t['thing_def']}: makes {', '.join(makes[:30]) or 'nothing yet'}. "
                     f"Orders now: {', '.join(orders) or 'NONE, it stands idle'}")
    return lines


def _craft(params: dict[str, Any]) -> None:
    item = str(params.get("item") or params.get("def_name") or params.get("recipe") or "").strip()
    if not item:
        raise ValueError('craft needs "item", the def name of what to make')
    tables = _tables()
    options = [(t, r) for t in tables for r in _recipes(t["id"])
               if item.lower() in [str(r["def_name"]).lower(), *(p.lower() for p in _products(r))]]
    if not options:
        raise ValueError(_why_not(item, {str(t["thing_def"]) for t in tables}))

    def batch(r: dict[str, Any]) -> int:
        return max(1, sum(int(p["count"]) for p in r.get("products") or [] if str(p["thing_def"]).lower() == item.lower()))

    smallest = min(batch(r) for _, r in options)  # the one that needs the fewest ingredients at once
    options = [(t, r) for t, r in options if batch(r) == smallest]
    recipe = options[0][1]
    keep = params.get("keep")
    if keep is None:
        amount = math.ceil(int(params.get("count") or 1) / smallest)
        body: dict[str, Any] = {"repeat_mode": "RepeatCount", "repeat_count": amount}
    elif recipe.get("products"):
        amount = int(keep)
        body = {"repeat_mode": "TargetCount", "target_count": amount}
    else:  # butchering has no fixed product to count
        amount = int(keep)
        body = {"repeat_mode": "Forever"}
    if material := params.get("material"):
        body["allowed_materials"] = [str(material)]

    # agents repeat themselves: the same order again changes the one there instead of piling up
    benches = {t["id"]: t for t, r in options if r["def_name"] == recipe["def_name"]}
    for table in benches:
        for b in _bills(table):
            if b["recipe_def_name"] == recipe["def_name"] and b["repeat_mode"] == body["repeat_mode"]:
                path = f"building_id={table}&bill_id={b['load_id']}"
                if amount > 0:
                    _ask("PUT", f"/api/v1/buildings/bill/update?{path}", body)
                else:
                    _ask("DELETE", f"/api/v1/buildings/bill/remove?{path}")
                return
    if amount > 0:
        table = min(benches.values(), key=lambda t: t.get("bills_count") or 0)["id"]
        _ask("POST", f"/api/v1/buildings/bills/add?building_id={table}", {"recipe_def_name": recipe["def_name"], **body})


def makers(item: str) -> list[str]:
    """The workbenches the game has for making an item."""
    try:
        ways = _ask("GET", f"/api/v1/item/recipes?def_name={item}")["recipes"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        ways = []
    return list(dict.fromkeys(str(p["def_name"]) for w in ways for p in w.get("produced_at") or []))


def _why_not(item: str, have: set[str]) -> str:
    made_at = makers(item)
    if not made_at:
        return f"the game has no recipe that makes {item}"
    if have & set(made_at):
        return f"{item} can't be made yet: its research is not finished"
    return f"no workbench here makes {item}. Build one of: {', '.join(made_at[:5])}"


async def craft(params: dict[str, Any]) -> None:
    """Order a workbench to make something. The colonists do it with the colony's materials, as in the game."""
    await asyncio.to_thread(_craft, params)


# ---------------------------------------------------------------- every turn

def _look(center: tuple[int, int] | None, people: int) -> Counter[str]:
    near, far = count(center)
    for kept, counted in ((_have, near), (_away, far)):
        kept.clear()
        kept.update(counted)
    _stock[:] = _reserve_lines(near, far, people)
    _benches[:] = _bench_lines()
    return near


async def survey(state: Any) -> Any:
    """Count before the agents think. Returns the state with the real amounts, or as it was if the game fails."""
    _stock.clear()
    _benches.clear()
    terrain = state.map.terrain
    try:
        near = await asyncio.to_thread(
            _look, tuple(terrain.colony_center) if terrain else None, max(1, len(state.colonists)))
        real = state.resources.model_copy(update={
            "steel": near["Steel"], "wood": near["WoodLog"], "components": near["ComponentIndustrial"],
            "silver": near["Silver"], "medicine": _group("medicine", near), "items": dict(near.most_common(50))})
        return state.model_copy(update={"resources": real})
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("could not count the stock", exc_info=True)
        return state


def away(item: str) -> int:
    """How many of an item lie far from the base. Builders walk there for them."""
    return _away[item]


def everything() -> Counter[str]:
    """All that colonists may use, near the base or not."""
    return _have + _away


def text(crafts: bool) -> str:
    """What the prompt of an agent says about stock and, if it can order crafting, about workbenches."""
    parts = ["\n".join(_stock)] if _stock else []
    if crafts:
        parts.append("WORKBENCHES (order them with craft; nothing is cooked or made without an order, and a colonist "
                     "needs the matching work type enabled):\n" + ("\n".join(_benches) or "- none built yet"))
    return "\n\n".join(parts)
