"""What the colony has, how much of it is worth keeping, and orders to make more.

RLE counts only what lies in a stockpile and reports the colony's wealth as silver, so the AI played believing
it was poor. Colonists use anything near the base that is not forbidden, and that is what is counted here.
What they leave alone is listed apart: forbidden things (a raid's loot comes so) and the dead, with the
`unforbid` action to let colonists take them.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import Counter
from typing import Any

import httpx

from rimharness import engine, memory, watch
from rimharness.sites import REACH

logger = logging.getLogger("rimharness")
JUNK = ("Plant_", "Filth", "Chunk", "Corpse_", "Mineable")
TABLES = 12  # workbenches described to the agents
RESERVES = {"meals": "meals ready to eat", "medicine": "medicine"}  # groups; anything else is a def name
RAW = ("Raw", "Meat_", "Egg", "Milk")  # food to cook, or to eat raw when there is nothing else
FORBID = "/api/v1/things/set-forbidden"
LYING = 12  # kinds of things lying around described to the agents
USE = {"CorpsesAnimal": "meat and leather once butchered", "CorpsesHumanlike": "what they wore"}

_stock: list[str] = memory.keep([], "stock._stock")
_benches: list[str] = memory.keep([], "stock._benches")
_have: Counter[str] = memory.keep(Counter(), "stock._have")
_away: Counter[str] = memory.keep(Counter(), "stock._away")
_lying: list[dict[str, Any]] = memory.keep([], "stock._lying")  # forbidden things and the dead, closest first
_around: list[str] = memory.keep([], "stock._around")  # the same, as the prompt says it
_spoiling: list[str] = memory.keep([], "stock._spoiling")  # what the weather wears or rots, with a newer mod
SPOILING = 8  # kinds of things going bad described to the agents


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

def count(center: tuple[int, int] | None = None, things: list[dict[str, Any]] | None = None) -> tuple[Counter[str], Counter[str]]:
    """(near, far): items colonists may use, by def name. Forbidden ones are left out."""
    near: Counter[str] = Counter()
    far: Counter[str] = Counter()
    for t in _ask("GET", "/api/v1/map/things?map_id=0") or [] if things is None else things:
        name = str(t.get("def_name") or "")
        if name and not t.get("is_forbidden") and not name.startswith(JUNK):
            p = t.get("position") or {}
            close = center is None or math.dist(center, (p.get("x", 0), p.get("z", 0))) <= REACH
            (near if close else far)[name] += int(t.get("stack_count") or 1)
    return near, far


def _gather(things: list[dict[str, Any]], center: tuple[int, int] | None) -> None:
    """What colonists leave alone: forbidden things, and the dead, by kind and whether they are forbidden."""
    kinds: dict[tuple[str, bool], dict[str, Any]] = {}
    for t in things:
        name, banned = str(t.get("def_name") or ""), bool(t.get("is_forbidden"))
        dead = name.startswith("Corpse_")
        if not name or "position" not in t or "thing_id" not in t or not (dead or banned and not name.startswith(JUNK)):
            continue
        k = kinds.setdefault((name, banned), {"def": name, "label": watch._plain(t.get("label")), "forbidden": banned, "ids": [],
                                              "n": 0, "at": [], "use": next((USE[c] for c in t.get("categories") or [] if c in USE), "")})
        if k["label"] != watch._plain(t.get("label")):  # people: each has a name, so the kind speaks for them all
            k["label"] = name.removeprefix("Corpse_").lower() + " (dead)"
        k["ids"].append(int(t["thing_id"]))
        k["n"] += int(t.get("stack_count") or 1)
        k["at"].append(watch._at(t))
    far = (lambda at: math.dist(center, at)) if center else (lambda at: 0.0)
    for k in kinds.values():
        k["at"].sort(key=far)
    _lying[:] = sorted(kinds.values(), key=lambda k: far(k["at"][0]))


def _lying_lines(center: tuple[int, int] | None) -> list[str]:
    if not _lying:
        return []
    lines = ["LYING AROUND (colonists leave forbidden things alone: unforbid lets them take them, and they store "
             "only what a stockpile accepts; butchering is a craft order at a butcher spot or table):"]
    danger = [(a["name"], a["at"]) for _, a in watch._standing() if "at" in a]
    for k in _lying[:LYING]:
        at = k["at"][0]
        where = f"at {at[0]},{at[1]}" + (f", {math.dist(center, at):.0f} cells from the base" if center else "")
        near = sorted({n for n, a in danger if math.dist(a, at) <= 20})
        lines.append(f"- {k['label']}" + (f" x{k['n']}" if k["n"] > 1 else "") + (", forbidden" if k["forbidden"] else "")
                     + f", {where}" + (f" ({len(k['at']) - 1} more elsewhere)" if len(k["at"]) > 1 else "")
                     + (f": {k['use']}" if k["use"] else "") + (f". Attackers nearby: {', '.join(near)}" if near else ""))
    if len(_lying) > LYING:
        lines.append(f"- and {len(_lying) - LYING} more kinds")
    return lines


def unforbid(params: dict[str, Any]) -> None:
    """Let colonists take what lies forbidden: one kind ("item", a def name or its label) or everything ("all")."""
    want = str(params.get("item") or params.get("target") or "").strip().lower()
    if not want:
        raise ValueError('unforbid needs "item": a kind listed LYING AROUND, or "all"')
    kinds = [k for k in _lying if k["forbidden"] and (want == "all" or want in (k["def"].lower(), k["label"].lower()))]
    if not kinds:
        listed = sorted({k["label"] for k in _lying if k["forbidden"]})
        raise ValueError(f"nothing forbidden called {want!r} lies on the map"
                         + (f"; forbidden now: {', '.join(listed)}" if listed else "; nothing is forbidden now"))
    ids = [i for k in kinds for i in k["ids"]]
    _ask("POST", FORBID, {"map_id": 0, "thing_ids": ids, "forbidden": False})
    for k in kinds:
        k["forbidden"] = False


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

def _spoiling_lines(things: list[dict[str, Any]], center: tuple[int, int] | None) -> list[str]:
    """What loses hit points where it lies, and what rots, soonest first: the game's own counts."""
    kinds: dict[tuple[str, str], dict[str, Any]] = {}
    for t in things:
        name = str(t.get("def_name") or "")
        if not name or name.startswith(JUNK) and not name.startswith("Corpse_"):
            continue
        n = int(t.get("stack_count") or 1)
        wear, rot = float(t.get("deterioration_per_day") or 0), t.get("rot_days_left")
        if rot is not None:  # food and the dead: rotting comes long before wearing away
            k = kinds.setdefault(("rot", name), {"n": 0, "days": [], "at": [], "roofed": False})
            k["days"].append(float(rot))
        elif wear > 0:
            k = kinds.setdefault(("wear", name), {"n": 0, "days": [], "at": [], "roofed": False})
            k["days"].append(float(t.get("hit_points") or 0) / wear)
            k["roofed"] |= bool(t.get("roofed"))
        else:
            continue
        k["n"] += n
        k["at"].append(watch._at(t))
    if not kinds:
        return []
    lines = ["GOING BAD (the game's counts where each lies: rain and no roof wear things down, warmth rots food; a roof "
             "over a stockpile stops the wear, and a cold room keeps food longer):"]
    for (what, name), k in sorted(kinds.items(), key=lambda x: min(x[1]["days"]))[:SPOILING]:
        soon = min(k["days"])
        at = min(k["at"], key=lambda a: math.dist(center, a)) if center else k["at"][0]
        where = f"at {at[0]},{at[1]}" + (f" and {len(k['at']) - 1} more places" if len(k["at"]) > 1 else "")
        lines.append(f"- {name} x{k['n']}, {where}: " + (
            f"worn away in {soon:.0f} days" + (" (some under a roof but outdoors in temperature)" if k["roofed"] else "")
            if what == "wear" else ("rotting now" if soon <= 0 else f"starts to rot in {soon:.1f} days")))
    if len(kinds) > SPOILING:
        lines.append(f"- and {len(kinds) - SPOILING} more kinds")
    return lines


def spoiling() -> str:
    return "\n".join(_spoiling)


def _look(center: tuple[int, int] | None, people: int) -> Counter[str]:
    things = _ask("GET", "/api/v1/map/things?map_id=0") or []
    near, far = count(center, things)
    for kept, counted in ((_have, near), (_away, far)):
        kept.clear()
        kept.update(counted)
    _gather(things, center)
    _stock[:] = _reserve_lines(near, far, people)
    _around[:] = _lying_lines(center)
    _spoiling[:] = _spoiling_lines(things, center)
    _benches[:] = _bench_lines()
    return near


async def survey(state: Any) -> Any:
    """Count before the agents think. Returns the state with the real amounts, or as it was if the game fails."""
    _stock.clear()
    _benches.clear()
    _lying.clear()
    _around.clear()
    _spoiling.clear()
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


def text(crafts: bool, unforbids: bool = False) -> str:
    """What the prompt of an agent says about stock, and about workbenches and what lies around if it can use them."""
    parts = ["\n".join(_stock)] if _stock else []
    if unforbids and _around:
        parts.append("\n".join(_around))
    if crafts:
        parts.append("WORKBENCHES (order them with craft; nothing is cooked or made without an order, and a colonist "
                     "needs the matching work type enabled):\n" + ("\n".join(_benches) or "- none built yet"))
    return "\n\n".join(parts)
