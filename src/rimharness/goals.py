"""The standing goal: broken into steps and proven against the game.

The colony chief (chief.py) reviews the steps every turn. Each has an owner and, whenever possible, a check that this
module measures on real game data. The model proposes; a step with a check is done only when the game says so.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

import httpx

from rimharness import DATA, control, engine, memory

GOAL = DATA / "goal.txt"
MAX_STEPS = 8
STATUSES = ("todo", "doing", "done", "blocked")
ALIASES = {"woodlog": "wood", "componentindustrial": "components", "medicineindustrial": "medicine"}

_plan: dict[str, Any] = memory.keep({"goal": "", "status": "active", "steps": [], "note": ""}, "goals._plan")
_last_turn: list[str] = memory.keep([], "goals._last_turn")
_failed: dict[str, int] = memory.keep({}, "goals._failed")  # refused order -> turns it is still remembered
REMEMBER_TURNS = 6


def read_goal() -> str:
    try:
        return GOAL.read_text(encoding="utf-8-sig").strip()[:2000]
    except OSError:
        return ""


def write_goal(text: str) -> None:
    GOAL.parent.mkdir(parents=True, exist_ok=True)
    GOAL.write_text(text, encoding="utf-8")


def seal(goal: str) -> bool:
    """A met goal is consumed and the colony keeps living on its own. One set meanwhile by the player stays."""
    if not goal or read_goal() != goal:
        return False
    write_goal("")
    return True


# ---------------------------------------------------------------- measuring

def date() -> str | None:
    try:
        return str(engine.game("GET", "/api/v1/datetime?map_id=0")["datetime"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None


def gather(state: Any) -> dict[str, Any]:
    """The facts a goal is judged on. `state` is RLE's GameState."""
    try:  # RLE's own list is capped, which would miscount a big base
        found = engine.game("GET", "/api/v1/map/buildings?map_id=0", 10)
        found = found if isinstance(found, list) else [found] if isinstance(found, dict) else []
        buildings = Counter(str(b.get("def") or b.get("def_name") or "") for b in found)
    except (httpx.HTTPError, ValueError):
        buildings = Counter(s.def_name for s in state.map.structures)
    r = state.resources
    stored = {k: getattr(r, k) for k in ("food", "medicine", "steel", "wood", "components", "silver")}
    return {
        "day": state.colony.day, "date_and_hour": date(),
        "colonists": [{
            "name": c.name, "health": round(c.health, 2), "mood": round(c.mood, 2), "job": c.current_job,
            "best_skills": dict(sorted(c.skills.items(), key=lambda x: -x[1])[:4]), "injuries": c.injuries[:4],
        } for c in state.colonists],
        "stored": {**{k: v for k, v in r.items.items() if v}, **stored},
        "buildings": dict(buildings.most_common(60)),
        "enclosed_rooms": [{"role": x.role, "size": x.size, "beds": x.bed_count} for x in state.map.rooms
                           if x.size > 1][:30],  # the game also calls a one-cell gap between walls a room
        "zones": [{"type": z.zone_type, "cells": z.cell_count, "plant": z.plant_def} for z in state.map.zones][:30],
        "crops_sown": getattr(state.map.farm_summary, "planted_cells", None),  # a new field is sown little by little
        "research": {"current": state.research.current_project, "progress": state.research.progress,
                     "finished": list(state.research.completed)},
        "threats": [{"type": t.threat_type, "enemies": t.enemy_count} for t in state.threats],
        "alerts": [a.label for a in state.alerts][:12],
        "temperature": state.weather.temperature,
    }


def _num(v: Any, default: int = 1) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def measure(check: Any, facts: dict[str, Any]) -> tuple[bool | None, str]:
    """(met, what was found); met is None when there is nothing measurable."""
    if not isinstance(check, dict):
        return None, ""
    kind, count = check.get("type"), _num(check.get("count"))
    if kind == "building":
        defs = check.get("defs") or check.get("def") or []
        defs = [str(d) for d in (defs if isinstance(defs, list) else [defs])]
        if not defs:
            return None, ""
        n = sum(facts["buildings"].get(d, 0) for d in defs)
        return n >= count, f"{n} of {count:g} {'/'.join(defs)}"
    if kind == "room":
        beds, size = _num(check.get("beds"), 0), _num(check.get("size"), 1)
        rooms = facts["enclosed_rooms"]
        n = sum(x["beds"] >= beds and x["size"] >= size for x in rooms)
        return n >= count, f"{n} of {count:g} rooms like that, {len(rooms)} enclosed in all"
    if kind == "resource":
        name = str(check.get("name") or "")
        stored = {k.lower(): v for k, v in facts["stored"].items()}
        n = max(stored.get(name.lower(), 0), stored.get(ALIASES.get(name.lower(), ""), 0))
        return (n >= count, f"{n:g} of {count:g} {name}") if name else (None, "")
    if kind == "zone":
        zone, plant, cells = str(check.get("zone") or "").lower(), check.get("plant"), _num(check.get("cells"))
        n = sum(z["cells"] for z in facts["zones"]
                if zone[:4] in str(z["type"]).lower() and (not plant or not z["plant"] or z["plant"] == plant))
        return n >= cells, f"{n} of {cells:g} cells"
    if kind == "research":
        name = str(check.get("project") or "")
        done = name.lower() in {str(x).lower() for x in facts["research"]["finished"]}
        return (done, f"{name} {'finished' if done else 'not finished'}") if name else (None, "")
    if kind == "colonists":
        return len(facts["colonists"]) >= count, f"{len(facts['colonists'])} of {count:g} colonists"
    if kind == "days":
        return facts["day"] >= count, f"day {facts['day']} of {count:g}"
    return None, ""


# ---------------------------------------------------------------- planning

def adopt(answer: Any, facts: dict[str, Any]) -> None:
    """Take the steps of the chief's answer, letting the measurements overrule it."""
    raw = answer.get("steps") if isinstance(answer, dict) else None
    steps: list[dict[str, Any]] = []
    for s in raw[:MAX_STEPS] if isinstance(raw, list) else []:
        if not isinstance(s, dict) or not str(s.get("text") or "").strip():
            continue
        met, found = measure(s.get("check"), facts)
        said = s.get("status") if s.get("status") in STATUSES else "todo"
        evidence = " ".join(str(s.get("evidence") or "").split())[:200]
        if met is not None:
            status = "done" if met else "doing" if said == "done" else said
        else:  # nothing to measure: the model has to show why
            status = "doing" if said == "done" and not evidence else said
        steps.append({
            "text": str(s["text"]).strip()[:200], "owner": str(s.get("owner") or ""), "status": status,
            "check": s.get("check") if met is not None else None, "measured": found, "evidence": evidence,
        })
    if not steps:
        raise ValueError("the chief returned no steps")
    finished = all(s["status"] == "done" for s in steps)
    _plan.update(
        steps=steps, note=" ".join(str(answer.get("note") or "").split())[:400],
        status="done" if finished and answer.get("goal_met") is True
        else "blocked" if answer.get("blocked") is True and not finished else "active",
    )


def start(goal: str) -> None:
    """A new goal begins without a plan."""
    if goal != _plan["goal"]:
        _plan.update(goal=goal, status="active", steps=[], note="")


def previous(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """The plan so far, measured now."""
    return [{**s, "measured": measure(s["check"], facts)[1] or None} for s in _plan["steps"]]


def publish(goal: str) -> None:
    """Show the plan to the player, and consume the goal once it is met."""
    consumed = seal(goal) if _plan["status"] == "done" else False
    control.report("goal", goal=goal, status=_plan["status"], note=_plan["note"], consumed=consumed, steps=[
        {k: s[k] for k in ("text", "owner", "status", "measured", "evidence")} for s in _plan["steps"]])


_ordered: list[str] = memory.keep([], "goals._ordered")  # last turn's orders the game took, and who gave them


def last_turn() -> list[str]:
    return _last_turn


def remember(step: Any, execution: Any) -> None:
    """Keep what the agents tried last turn, so the next plan reacts to it."""
    lines = [f"- {p.role}: {' '.join(p.summary.split())[:200]}" for p in step.proposals if p.role != "map_analyst"]
    who = {_key(a): p.role for p in step.proposals for a in getattr(p, "actions", ())}
    for f in list(_failed):
        _failed[f] -= 1
        if not _failed[f]:
            del _failed[f]
    _ordered.clear()
    for o in execution.outcomes[:30]:
        what = _what(o)
        by = who.get(_key(o), "")
        lines.append(f"- order {o.action_type} {what}".rstrip() + (f" by {by}" if by else "")
                     + (": sent" if o.success else f": FAILED, {o.error}"))
        if o.success and o.action_type != "no_action":
            _ordered.append(f"- {by or 'someone'}: {o.action_type} {_detail(o)}".rstrip())
        if not o.success:
            why = f"- order {o.action_type} {what}".rstrip() + f" FAILED: {' '.join(str(o.error).split())[:160]}"
            _failed.pop(why, None)  # the newest go last
            _failed[why] = REMEMBER_TURNS
    _last_turn[:] = lines


def _key(a: Any) -> str:
    return json.dumps([a.action_type, str(getattr(a, "target_colonist_id", "") or ""), a.parameters or {}], sort_keys=True,
                      default=str)


def _detail(o: Any) -> str:
    """What an order was about, short: the thing, and where or for whom."""
    p = o.parameters or {}
    where = next((f"at x={p[x]},z={p[z]}" for x, z in (("x", "z"), ("x1", "z1")) if x in p and z in p), "")
    whom = f"for colonist {o.target_colonist_id}" if getattr(o, "target_colonist_id", None) else ""
    return " ".join(x for x in (_what(o), where, whom) if x)


def ordered(role: str) -> str:
    """What the team ordered last turn and the game took, so nobody orders it again nor against it."""
    if not _ordered:
        return ""
    return ("ORDERED LAST TURN by the team, taken by the game (it may still be under way: do not order it again, nor "
            "against it, unless it is wrong):\n" + "\n".join(_ordered[:25]))


def _what(order: Any) -> str:
    p = order.parameters or {}
    return str(p.get("def_name") or p.get("item") or p.get("lot") or p.get("room") or p.get("type") or "")


def last_failures() -> list[str]:
    """The orders the game refused lately, so the agents do not repeat them."""
    return list(_failed)[-10:]


def for_agent(role: str) -> str:
    """The goal and its plan, as one agent reads them."""
    goal = read_goal()
    if not goal:
        return ""
    current = _plan["goal"] == goal
    if current and _plan["status"] == "done":
        return (f"PLAYER'S GOAL, ALREADY MET: <<<{goal}>>>\nDo not undo it and do not repeat it. Carry on with your "
                "usual priorities.")
    text = (
        "PLAYER'S GOAL (set by the human player, may change between turns). It outranks the default playbook and "
        "your usual priorities. Do whatever your role can do to advance it using ALLOWED ACTIONS only, keep "
        "colonists alive, and say in your summary how this turn advances it or what blocks it:\n"
        f"<<<{goal}>>>"
    )
    if current and _plan["steps"]:
        text += "\nPLAN (measured on the real game). Work on the first unfinished steps; those marked YOURS are up to you:\n"
        for i, s in enumerate(_plan["steps"], 1):
            mine = " YOURS" if s["owner"] == role and s["status"] != "done" else ""
            text += f"{i}. [{s['status']}]{mine} {s['text']}" + (f" ({s['measured']})" if s["measured"] else "") + "\n"
    return text.rstrip()
