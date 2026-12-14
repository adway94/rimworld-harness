"""The standing goal: broken into steps, reviewed every turn, and proven against the game.

A planner call runs at the start of each turn, next to the map analysis. It splits the goal into steps,
each with an owner and, whenever possible, a check that this module measures on real game data. The model
proposes; a step with a check is done only when the game says so.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from typing import Any

import httpx

from rimharness import DATA, agents, control, engine, knowledge, quests

logger = logging.getLogger("rimharness")
GOAL = DATA / "goal.txt"
MAX_STEPS = 8
STATUSES = ("todo", "doing", "done", "blocked")
ALIASES = {"woodlog": "wood", "componentindustrial": "components", "medicineindustrial": "medicine"}

_plan: dict[str, Any] = {"goal": "", "status": "active", "steps": [], "note": "", "tick": None}
_last_turn: list[str] = []
_failed: dict[str, int] = {}  # refused order -> turns it is still remembered
REMEMBER_TURNS = 6

SYSTEM = """You are the planner of a RimWorld colony run by a team of AI agents. The player set a goal. Every turn \
you keep a short plan for it and judge, from evidence, what is already done.

Reply with ONLY one JSON object:
{"steps": [{"text": "<concrete outcome>", "owner": "<agent name>", "status": "todo|doing|done|blocked", \
"check": {...} or null, "evidence": "<what in the data shows its status>"}], "goal_met": true|false, \
"blocked": true|false, "note": "<one or two sentences for the player: progress, or what blocks it>"}

Rules:
- 1 to 8 steps, in the order they must happen. Each is an outcome someone can verify, not an activity.
- Include what the goal silently needs (materials, research, skills), but nothing unrelated to the goal.
- Keep the steps and wording of the previous plan unless something changed. If a step keeps failing, change the \
approach instead of repeating it.
- owner must be one of the listed agents, the one whose actions can achieve the step.
- Give every step a check when one of these fits; the harness measures it and its result overrules you:
  {"type": "building", "defs": ["Bed", "DoubleBed"], "count": 3}   finished buildings, any of those def names
  {"type": "room", "beds": 1, "size": 9, "count": 3}               enclosed rooms with at least that each; this \
one means three separate bedrooms, a single room with three beds counts as one
  {"type": "resource", "name": "WoodLog", "count": 200}            stored amount
  {"type": "zone", "zone": "growing", "plant": "Plant_Rice", "cells": 25}
  {"type": "research", "project": "Electricity"}                   finished project
  {"type": "colonists", "count": 4}
  {"type": "days", "count": 10}                                    colony age in days
- "measured" in the previous plan is the real result. If a step you believed done measures false, it is not done.
- goal_met is true only when the whole goal, as the player wrote it, is achieved right now.
- blocked is true only when no agent can move it forward; say in note what the player could do."""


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
        "day": state.colony.day,
        "colonists": [{
            "name": c.name, "health": round(c.health, 2), "mood": round(c.mood, 2), "job": c.current_job,
            "best_skills": dict(sorted(c.skills.items(), key=lambda x: -x[1])[:4]), "injuries": c.injuries[:4],
        } for c in state.colonists],
        "stored": {**{k: v for k, v in r.items.items() if v}, **stored},
        "buildings": dict(buildings.most_common(60)),
        "enclosed_rooms": [{"role": x.role, "size": x.size, "beds": x.bed_count} for x in state.map.rooms
                           if x.size > 1][:30],  # the game also calls a one-cell gap between walls a room
        "zones": [{"type": z.zone_type, "cells": z.cell_count, "plant": z.plant_def} for z in state.map.zones][:30],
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
    """Take the planner's answer, letting the measurements overrule it."""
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
        raise ValueError("the planner returned no steps")
    finished = all(s["status"] == "done" for s in steps)
    _plan.update(
        steps=steps, note=" ".join(str(answer.get("note") or "").split())[:400],
        status="done" if finished and answer.get("goal_met") is True
        else "blocked" if answer.get("blocked") is True and not finished else "active",
    )


def _prompt(goal: str, facts: dict[str, Any]) -> str:
    team = "\n".join(f"- {a.name}: {a.description} Actions: {', '.join(sorted(a.actions))}"
                     for a in agents.load() if a.enabled and a.name != "map_analyst")
    parts = [f"PLAYER'S GOAL:\n<<<{goal}>>>", f"AGENTS:\n{team}",
             f"COLONY NOW:\n{json.dumps(facts, ensure_ascii=False, default=str)}"]
    known = knowledge.search(goal, 6)
    if known:
        parts.append("GAME FACTS (exact def names):\n" + "\n".join(f"- {k}" for k in known))
    if asking := quests.active():
        parts.append("ACTIVE QUESTS (the quest_runner owns them; give a step to it when one needs them):\n"
                     + "\n".join(f"- {q['name']}: {q['description'][:200]}" for q in asking))
    if _plan["steps"]:
        before = [{**s, "measured": measure(s["check"], facts)[1] or None} for s in _plan["steps"]]
        parts.append(f"PREVIOUS PLAN:\n{json.dumps(before, ensure_ascii=False)}")
    if _last_turn:
        parts.append("LAST TURN:\n" + "\n".join(_last_turn))
    parts.append(f"Write text, evidence and note in {engine.language()}. Reply with ONLY the JSON object.")
    return "\n\n".join(parts)


async def review(harness: Any, state: Any) -> None:
    """Update the plan. Never raises: without a planner the agents still have the goal."""
    goal = read_goal()
    if goal != _plan["goal"]:
        _plan.update(goal=goal, status="active", steps=[], note="", tick=None)
    if not goal or _plan["status"] == "done" or _plan["tick"] == state.colony.tick:
        return
    try:
        facts = await asyncio.to_thread(gather, state)
        agent = harness.agents[0]
        result = await asyncio.wait_for(agent.provider.acomplete(
            agent._build_messages(SYSTEM, _prompt(goal, facts)), temperature=0.2, max_tokens=agent.max_tokens,
            **agent._provider_kwargs,
        ), harness._role_timeout_s)
        from rle.agents.json_repair import repair_json

        adopt(json.loads(repair_json(result.content.split("</think>")[-1].strip())), facts)
    except Exception as exc:
        logger.warning("goal review failed", exc_info=True)
        control.report("goal_error", reason=f"{type(exc).__name__}: {exc}"[:200])
        return
    _plan["tick"] = state.colony.tick  # an interrupted turn does not need to plan again
    consumed = seal(goal) if _plan["status"] == "done" else False
    control.report("goal", goal=goal, status=_plan["status"], note=_plan["note"], consumed=consumed, steps=[
        {k: s[k] for k in ("text", "owner", "status", "measured", "evidence")} for s in _plan["steps"]])


def remember(step: Any, execution: Any) -> None:
    """Keep what the agents tried last turn, so the next plan reacts to it."""
    lines = [f"- {p.role}: {' '.join(p.summary.split())[:200]}" for p in step.proposals if p.role != "map_analyst"]
    for f in list(_failed):
        _failed[f] -= 1
        if not _failed[f]:
            del _failed[f]
    for o in execution.outcomes[:30]:
        what = _what(o)
        lines.append(f"- order {o.action_type} {what}".rstrip() + (": sent" if o.success else f": FAILED, {o.error}"))
        if not o.success:
            why = f"- order {o.action_type} {what}".rstrip() + f" FAILED: {' '.join(str(o.error).split())[:160]}"
            _failed.pop(why, None)  # the newest go last
            _failed[why] = REMEMBER_TURNS
    _last_turn[:] = lines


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
