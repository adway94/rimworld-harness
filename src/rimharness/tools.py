"""Tools an agent may call while it thinks: questions that code answers with numbers and places.

They come from what the agents asked and worked out by hand, turn after turn, in past games. They only look: the
agent still decides, and orders only through its actions. The model asks, the harness answers and passes the answer
back, a few rounds at most; then the plan is due.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import re
from collections import Counter
from collections.abc import Callable
from typing import Any

from rimharness import control, engine, guides, knowledge, layout, ledger, memory, places, sites, stock, supply, taming, watch

logger = logging.getLogger("rimharness")
ROUNDS = 3  # rounds of questions before the plan is due
LAST = ("That was your last round of tools. Answer now with your plan, in the JSON asked for above, "
        "without calling any tool.")  # offering no tool is not enough: the model then wrote its call as text
_center: list[tuple[int, int]] = memory.keep([], "tools._center")  # the colony center of this turn


def _at(r: sites.Rect) -> str:
    return f"x1={r[0]},z1={r[1]},x2={r[2]},z2={r[3]}"


def _name(item: str, names: Any) -> str:
    return next((k for k in names if k.lower() == item.lower()), item)


def look_up(what: str) -> str:
    found = [*knowledge.search(what, 4), *(f"{p.title}: {p.text}" for p in guides.search(what, 1))]
    return "\n".join(found) or f"Nothing about {what!r} in the game's data. Try a def name, like Bed or Steel."


def _chunks() -> tuple[Counter, Counter]:
    """Stone and slag chunks on the map, near the base and farther: the stock leaves rubble out."""
    near, far = Counter(), Counter()
    for x in engine.game("GET", "/api/v1/map/things?map_id=0", 20) or []:
        if str(x.get("def_name") or "").startswith("Chunk"):
            at = x.get("position") or {}
            close = not _center or math.dist(_center[0], (at.get("x", 0), at.get("z", 0))) <= stock.REACH
            (near if close else far)[str(x["def_name"])] += 1
    return near, far


def count(item: str) -> str:
    near, far = stock._have, stock._away
    if "chunk" in item.lower():
        near, far = _chunks()
        if item.lower().replace(" ", "") in ("chunk", "chunks", "stonechunks", "stonechunk"):
            return (f"{item}: {sum(near.values())} near the base ({', '.join(f'{n} {d}' for d, n in near.most_common()) or 'none'}), "
                    f"{sum(far.values())} farther away.")
    if item.lower() in ("meals", "medicine"):
        n, m = stock._group(item.lower(), near), stock._group(item.lower(), far)
    else:
        n, m = near[_name(item, near)], far[_name(item, far)]
    return f"{item}: {n} near the base, {m} farther away (colonists walk for those)."


def can_build(thing: str) -> str:
    if not knowledge.facts([thing]):
        return f"The game has no building named {thing!r}. Use look_up or buildable to find its def name."
    amount, usual, parts = supply.cost(thing)
    cost = [*([f"{amount} {usual} or another material"] if amount else []), *(f"{n} {d}" for d, n in parts.items())]
    have = [f"{stock._have[d]} {d}" for d in ([usual] if amount else []) + list(parts)]
    lacks = places._why_not(thing)
    return (f"{thing} costs {', '.join(cost) or 'nothing'}; the base has {', '.join(have) or 'all it needs'}. "
            + (f"It can't be built yet: it {lacks}." if lacks else "Nothing else is missing to order it."))


def buildable(menu: str) -> str:
    found = knowledge.menu(menu)
    if not found:
        return f"No building in the menu {menu!r}. Menus: {', '.join(knowledge.menus())}."
    ready = [f for d, f in found if not places._why_not(d)]
    later = [f"{d} ({places._why_not(d)})" for d, _ in found if places._why_not(d)]
    return "\n".join([f"Can be ordered now ({len(ready)}):", *ready[:15],
                      *([f"Not yet: {'; '.join(later[:12])}"] if later else [])])


def free_ground(width: int, height: int, fertile: bool = False) -> str:
    if not _center:
        return "The base was not looked at this turn."
    g = sites.ground()
    r = sites.find((int(width), int(height)), g["soil" if fertile else "solid"], sites._built() | layout.reserved(), _center[0])
    kind = "fertile soil" if fertile else "free ground"
    return f"{kind.capitalize()} for {width}x{height}, nearest the base: {_at(r)}." if r else f"No {kind} for {width}x{height} near the base."


def ground_at(x1: int, z1: int, x2: int, z2: int) -> str:
    g, cells = sites.ground(), list(sites._cells((min(x1, x2), min(z1, z2), max(x1, x2), max(z1, z2))))
    solid = sum(c in g["solid"] for c in cells)
    soil = sum(c in g["soil"] for c in cells)
    built = sum(c in layout._built for c in cells)
    planned = sum(c in layout._plans for c in cells)
    return (f"{len(cells)} cells: {solid} buildable ({soil} of them fertile), {len(cells) - solid} water, marsh or rough; "
            f"{built} with a building, {planned} with a plan.")


def where(name: str) -> str:
    key = name.strip().lower()
    for lot, r, door in layout._lots():
        if lot.lower() == key:
            return f"Lot {lot}: walls {_at(r)}, door at x={door[0]},z={door[1]}, {'free' if layout._free(r, door) else 'taken'}."
    for room in layout._seen["rooms"]:
        if room["name"].lower() == key or key in room["name"].lower():
            return f"Room {room['name']}: inside {_at(room['box'])}."
    for p in watch._people:
        if p["name"].lower() == key:
            return f"{p['name']} is at x={p['at'][0]},z={p['at'][1]}, doing {p['job'] or 'nothing'}."
    rooms = ", ".join(r["name"] for r in layout._seen["rooms"])
    return f"Nothing called {name!r}. Lots: {', '.join(n for n, _, _ in layout._lots())}. Rooms: {rooms}."


def best_at(skill: str) -> str:
    rows = sorted(((int(p["skills"].get(skill.lower()) or 0), p["name"]) for p in watch._people), reverse=True)
    return f"{skill}: " + ", ".join(f"{n} {lv}" for lv, n in rows) if rows else "Nobody was looked at this turn."


def fit_to_fight(name: str = "") -> str:
    return watch.fitness(name)


def _stat(facts: str, name: str) -> float | None:
    found = re.search(rf"(?:^|[;,] ){name} (-?[\d.]+)", facts)
    return float(found.group(1)) if found else None


def work_check() -> str:
    from rimharness import chief  # the chief reads this module

    return chief.work_check()


def trend(what: str, days: float = ledger.DAYS) -> str:
    return ledger.trend(what, float(days))


def materials(thing: str) -> str:
    """What a building would be like made of each material it takes, with the stock of each: from the game's data."""
    found = knowledge.facts([thing])
    if not found or "of stuff (" not in found[0]:
        return f"{thing} is not made of a material of your choice." if found else f"There is no building named {thing!r}."
    facts = found[0]
    count, cats = re.search(r"cost (\d+) of stuff \(([^)]*)\)", facts).groups()  # type: ignore[union-attr]
    base = {k: _stat(facts, k) for k in ("hp", "work_to_build", "flammability", "beauty")}
    rows, none = [], []
    chunks = _chunks()[0] if "Stony" in cats else Counter()  # the stock leaves rubble out; for stone it is what blocks are cut from
    for d, f in knowledge.materials(cats.split("/")):
        change = f.split("; material ", 1)[1].split(";", 1)[0]
        made = {}
        for k, b in base.items():
            m = re.search(rf"\b{k} (\+(-?[\d.]+) )?(x(-?[\d.]+))?", change)
            plus, times = (float(m.group(2) or 0), float(m.group(4) or 1)) if m else (0.0, 1.0)
            made[k] = None if b is None and not plus else ((b or 0) + plus) * times
        near, far = stock._have.get(d, 0), stock._away.get(d, 0)
        rubble = chunks.get("Chunk" + d[6:], 0) if d.startswith("Blocks") else 0
        if not (near or far or rubble):
            none.append(d)
            continue
        flame = made["flammability"]
        rows.append((-(near + far), f"- {d}: " + ", ".join(x for x in (
            f"hp {made['hp']:.0f}" if made["hp"] is not None else "",
            f"work {made['work_to_build']:.0f}" if made["work_to_build"] is not None else "",
            ("does not burn" if not flame else f"flammability {flame:.2f}") if flame is not None else "",
            f"beauty {made['beauty']:.0f}" if made["beauty"] else "") if x)
            + f"; have {near} near, {far} farther" + (f", and {rubble} {'Chunk' + d[6:]} near the base to cut into blocks at a "
                                                  "TableStonecutter" if rubble else "")))
    rows.sort()
    same = " Walls keep heat in the same whatever they are made of." if "menu Structure" in facts else ""
    return (f"{thing}: {count} of one material ({cats}) each. Made of each, from the game's data:{same}\n"
            + ("\n".join(r for _, r in rows) or "- none of them in stock")
            + (f"\nNot in stock: {', '.join(none[:12])}" if none else ""))


RINGS = (30, 60, 100)  # cells from the base; past the last, the rest of the map


def _rings(cells: dict[tuple[int, int], str], center: tuple[int, int], unit: str) -> list[str]:
    """How many of those cells lie at each distance from the base, and where most of them are in each."""
    out, inner = [], 0
    for outer in (*RINGS, None):
        ring = {c: k for c, k in cells.items() if math.dist(c, center) >= inner and (outer is None or math.dist(c, center) < outer)}
        name = f"{inner}-{outer} cells away" if outer else f"over {inner} cells away"
        if ring:
            spot = sites._densest(set(ring), center, 8, int(outer or 250), 1)
            kinds = Counter(ring.values())
            out.append(f"- {name}: {len(ring)} {unit}" + (f" ({', '.join(f'{n} {k}' for k, n in kinds.most_common(4))})"
                                                          if len(kinds) > 1 or next(iter(kinds)) else "")
                       + (f", most at {_at(spot[0])}" if spot else ""))
        else:
            out.append(f"- {name}: none")
        inner = outer or 0
    return out


def nearest(what: str) -> str:
    if not _center:
        return "The base was not looked at this turn."
    center, w = _center[0], what.strip()
    if w.lower() in ("trees", "tree", "wood", "woodlog"):
        cells, unit, label = {c: "" for c in sites.tree_cells()}, "trees", "Trees"
    elif w.lower() in ("animals", "animal", "hunt", "hunting", "meat", "game"):
        cells = {a["at"]: a["kind"] for a in taming._around.values()}
        unit, label = "wild animals", "Wild animals"
    elif (ore := sites.ore_cells(w)) is not None:
        cells, unit, label = {c: "" for c in ore}, f"cells of {w} a miner can reach", f"{w} to mine"
    else:
        cells = {}
        for t in engine.game("GET", "/api/v1/map/things?map_id=0", 20) or []:
            name, at = str(t.get("def_name") or ""), t.get("position") or {}
            if w.lower() in name.lower():
                cells[(int(at.get("x", 0)), int(at.get("z", 0)))] = name + (" forbidden" if t.get("is_forbidden") else "")
        unit, label = "lying on the map", f"{w}"
    if not cells:
        return f"No {w} anywhere on the map." if w.lower() not in ("animals", "animal", "hunt", "hunting", "meat", "game") \
            else "No wild animals on the map now."
    return f"{label} by distance from the base (x={center[0]},z={center[1]}); walking and hauling take longer the farther:\n" \
        + "\n".join(_rings(cells, center, unit))


SKILLS = ("construction", "plants", "mining", "cooking", "medicine", "social", "animals", "intellectual", "shooting", "melee",
          "crafting", "artistic")
ABOUT_BUILDING = re.compile(r"\b(cost|costs|price|materials?|build|built|buildable|needs?|research|requires?|requirements?)\b")
ABOUT_STOCK = re.compile(r"\b(how many|how much|count|stock|amount|have|left)\b")


def numbers(question: str) -> list[str]:
    """What the tools say about a question asked in words, when it is about costs, stock or skills. Often nothing."""
    q, out = question.lower(), []
    if (skill := next((s for s in SKILLS if s in q), None)) and re.search(r"\b(best|who|skills?|level)\b", q):
        out.append(best_at(skill))
    for word in dict.fromkeys(re.findall(r"[A-Za-z_]{3,}", question)):
        name = word if word[:1].isupper() else word.capitalize()
        facts = knowledge.facts([name])
        if facts and "[Building]" in facts[0] and ABOUT_BUILDING.search(q):
            out.append(can_build(name))
        elif ABOUT_STOCK.search(q) and any(k.lower() == word.lower() for k in [*stock._have, *stock._away]):
            out.append(count(_name(word, [*stock._have, *stock._away])))
    return out[:3]


def _spec(fn: Callable[..., str], doc: str, **params: tuple[str, str]) -> dict[str, Any]:
    required = [k for k, (t, _) in params.items() if not t.endswith("?")]
    props = {k: {"type": t.rstrip("?"), "description": d} for k, (t, d) in params.items()}
    return {"type": "function", "function": {"name": fn.__name__, "description": doc,
                                             "parameters": {"type": "object", "properties": props, "required": required}}}


TOOLS: dict[str, tuple[Callable[..., str], dict[str, Any]]] = {s["function"]["name"]: (f, s) for f, s in (
    (look_up, _spec(look_up, "What the game's data and guides say about a thing, a building, a plant, an animal or a topic.",
                    what=("string", "a def name or a few words"))),
    (count, _spec(count, "How many of an item the colony has, near the base and farther away; \"StoneChunks\" counts the chunks lying around to cut into blocks.",
                  item=("string", "def name like WoodLog, Steel, RawRice, or the groups meals and medicine"))),
    (can_build, _spec(can_build, "What a building costs, what the base has of that, and what is still missing: research, power, skill.",
                      thing=("string", "def name like Bed, Wall, FueledStove"))),
    (buildable, _spec(buildable, "The buildings of a menu of the game's build menu, split into those that can be ordered now and those not yet.",
                      menu=("string", "Furniture, Joy, Security, Production, Temperature, Power, Misc, Structure, Floors, Ideology..."))),
    (free_ground, _spec(free_ground, "The free rectangle of that size nearest to the base, checked against the game.",
                        width=("integer", "cells along x"), height=("integer", "cells along z"),
                        fertile=("boolean?", "true for soil that grows crops"))),
    (ground_at, _spec(ground_at, "What the ground of a rectangle is: buildable, fertile, water or rough, and what is built or planned on it.",
                      x1=("integer", ""), z1=("integer", ""), x2=("integer", ""), z2=("integer", ""))),
    (where, _spec(where, "Where something is: a lot of the base plan (A1), a room (R144-144 or its name), or a colonist.",
                  name=("string", "its name"))),
    (best_at, _spec(best_at, "The colonists from best to worst at a skill.",
                    skill=("string", "Construction, Plants, Mining, Cooking, Medicine, Social, Animals, Intellectual, Shooting, Melee, Crafting, Artistic"))),
    (fit_to_fight, _spec(fit_to_fight, "Whether colonists are in shape to fight: weapon, skill and health, as advice. "
                                       "Ask it before sending somebody against an enemy.",
                         name=("string?", "one colonist's name; leave it out for all"))),
    (materials, _spec(materials, "What a building would be like made of each material it can take: hit points, work, whether it "
                                 "burns, beauty, and how much of each the colony has, stone chunks to cut included.",
                      thing=("string", "def name of a building like Wall, Door, Bed, TableButcher"))),
    (work_check, _spec(work_check, "Each work set against what the colony needs now and what the agents asked: who has it on, "
                                   "with skill and priority, the best one who has it off, and the need, like untended wounds or "
                                   "short food.")),
    (trend, _spec(trend, "How a number went over the last days of this game, its change a day and, if falling, in how many days "
                         "it runs out. From the colony's own history, turn by turn.",
                  what=("string", "food_days, wealth, mood, population, meals, raw food, medicine, or an item's def name like Steel"),
                  days=("number?", "how many days back, 3 if not said"))),
    (nearest, _spec(nearest, "Where something is, by distance from the base: how much lies within 30, 60, 100 cells and "
                             "beyond, and where most of it is in each ring.",
                    what=("string", "trees, animals (to hunt), an ore like Steel, Silver, Gold, ComponentIndustrial, or an "
                                    "item lying around like Chunk, WoodLog, Steel"))),
)}

ROLES = {  # what each agent is offered; from what each one asked and worked out in past games
    "colony_chief": ("work_check", "count", "trend", "best_at", "can_build", "where", "look_up", "fit_to_fight", "materials"),
    "construction_planner": ("can_build", "buildable", "free_ground", "where", "count", "materials", "nearest"),
    "resource_manager": ("count", "trend", "free_ground", "nearest", "ground_at", "materials", "look_up"),
    "research_director": ("can_build", "buildable", "best_at", "look_up"),
    "defense_commander": ("fit_to_fight", "buildable", "can_build", "count", "trend", "where", "best_at"),
    "medical_officer": ("count", "trend", "best_at", "look_up"),
    "social_overseer": ("buildable", "can_build", "look_up"),
    "quest_runner": ("best_at", "count", "look_up"),
    "map_analyst": ("ground_at", "free_ground", "nearest", "where"),
}


def offered(role: str) -> list[str]:
    return [n for n in ROLES.get(role, ()) if n in TOOLS]


def text(role: str) -> str:
    """The line of the prompt that says the tools are there."""
    names = offered(role)
    return (f"TOOLS: you may call {', '.join(names)} before your answer, for numbers and places you would otherwise work "
            "out by hand. They only look; orders still go in your actions.") if names else ""


def survey(state: Any) -> None:
    terrain = state.map.terrain
    _center[:] = [tuple(terrain.colony_center)] if terrain and terrain.colony_center else []


def answer(name: str, arguments: str) -> str:
    """What a tool says, or why it can't. Never raises: the model reads it either way."""
    fn = TOOLS.get(name, (None, None))[0]
    if fn is None:
        return f"There is no tool named {name}."
    try:
        args = json.loads(arguments or "{}")
        return fn(**args)
    except (ValueError, TypeError) as exc:
        return f"{name} could not use those arguments: {exc}"
    except Exception as exc:  # a tool that fails must not end the agent's turn
        logger.warning("tool %s failed", name, exc_info=True)
        return f"{name} failed: {exc}"


async def complete(role: str, provider: Any, messages: Any, *, temperature: float, max_tokens: int, **extra: Any) -> Any:
    """The model's answer, after the questions it asked its tools."""
    control.keep(role, messages, role in watch._answering.get("roles", ()))
    tools = [TOOLS[n][1] for n in offered(role)]
    if not tools or not hasattr(provider, "_get_async_client"):
        return await provider.acomplete(messages, temperature=temperature, max_tokens=max_tokens, **extra)
    client = provider._get_async_client()
    kw = provider._build_create_kwargs(messages, temperature, max_tokens, None, extra)
    talk = list(kw.pop("messages"))
    used = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    asked: list[dict[str, str]] = []
    for round_ in range(ROUNDS + 1):
        last = round_ == ROUNDS
        if last:
            talk.append({"role": "user", "content": LAST})
        try:
            reply = await client.chat.completions.create(**kw, messages=talk, tools=tools, tool_choice="none" if last else "auto")
        except Exception as exc:
            raise provider._translate_error(exc) from exc
        for k in used:
            used[k] += getattr(reply.usage, k, 0) or 0 if reply.usage else 0
        said = reply.choices[0].message
        if not said.tool_calls or last:
            break
        talk.append(said.model_dump(exclude_none=True))
        for call in said.tool_calls:
            told = await asyncio.to_thread(answer, call.function.name, call.function.arguments)
            asked.append({"tool": call.function.name, "asked": call.function.arguments[:200], "answer": told[:400]})
            talk.append({"role": "tool", "tool_call_id": call.id, "content": told})
    if asked:
        control.report("tools", role=role, asked=asked, rounds=round_ + 1, wrote=used["completion_tokens"])
    return dataclasses.replace(provider._to_completion_result(reply), usage=used)
