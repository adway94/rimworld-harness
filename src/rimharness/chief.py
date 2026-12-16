"""The colony chief: decides what matters this turn, who does what and what each colonist works on.

One model call at the start of each turn, next to the map analysis and before the rest of the team. It keeps the
plan for the player's goal (goals.py measures it) and is the only one that sets work priorities: with five agents
setting them at once, colonists got a different plan every turn. If it does not answer, the agents decide on
their own for that turn, work priorities included.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from rimharness import agents, alerts, control, engine, goals, guides, knowledge, layout, ledger, memory, places, prison, quests, requests, stock, supply, taming, tools, watch

logger = logging.getLogger("rimharness")
NAME = "colony_chief"
WORK = ("Firefighter", "Patient", "Doctor", "PatientBedRest", "BasicWorker", "Warden", "Handling", "Cooking", "Hunting",
        "Construction", "Growing", "Mining", "PlantCutting", "Smithing", "Tailoring", "Art", "Crafting", "Hauling",
        "Cleaning", "Research")

_turn: dict[str, Any] = memory.keep({"key": None, "priorities": [], "tasks": {}, "plan": None, "quiet": False}, "chief._turn")
_notes: dict[str, str] = memory.keep({}, "chief._notes")  # what the agents told the chief last turn
_care: list[dict[str, Any]] = memory.keep([], "chief._care")  # each colonist: id, name, wounds nobody tended, down
_last_work: dict[str, dict[str, int]] = memory.keep({}, "chief._last_work")  # the work grid the chief read this turn
_skills: dict[str, dict[str, int]] = memory.keep({}, "chief._skills")  # each colonist's skills, this turn
_passions: dict[str, dict[str, int]] = memory.keep({}, "chief._passions")  # each colonist's passions: 1 a passion, 2 burning
PASSION = {1: "passion", 2: "burning passion"}
_food: dict[str, float] = memory.keep({}, "chief._food")  # days of food the colony has, as RLE counts them
FEED = (("Hunting", "Shooting"), ("Fishing", "Animals"), ("Growing", "Plants"), ("Cooking", "Cooking"))  # work, its skill
SHORT = 4  # days of food under which the food check is shown

SYSTEM = """You are the chief of a RimWorld colony run by a team of AI agents. Every turn you decide what matters now, \
give each agent one task and set what each colonist works on. The agents turn your tasks into orders.

Reply with ONLY one JSON object:
{"quiet": true|false, "priorities": ["<what the colony needs now>"], "tasks": {"<agent name>": "<its task this turn>" or null}, \
"alerts": [{"alert": "<its title>", "agent": "<agent name>", "doing": "<what solves it>"}], \
"work": {"<colonist name>": {"<WorkType>": <1-4>}}, \
"steps": [{"text": "<concrete outcome>", "owner": "<agent name>", "status": "todo|doing|done|blocked", \
"check": {...} or null, "evidence": "<what in the data shows its status>"}], "goal_met": true|false, \
"blocked": true|false, "note": "<one or two sentences for the player: progress, or what blocks it>", "questions": ["<short keywords in English>"], \
"requests": [{"id": <number>, "status": "done|refused|keep", "answer": "<one sentence for the agent>"}]}

quiet: true when nobody needs a new order: people have work, food and beds, what was ordered is on its way with its \
materials, and nothing is wrong. Then no agent is asked, the game runs longer, and it stops by itself if somebody is hurt, \
hungry or attacked, as any turn does. It is a good turn, not a failure: orders for the sake of ordering only take people off their work. \
Write in priorities what the colony is busy with, and tasks {}. false when there is something useful to order.

priorities: 1 to 3, the most important first. Lives come first (someone shut in, starving, bleeding, attacked), then \
the player's orders and goal, then growing. With a DANGER NOW, defense_commander gets the first task: who attacks what, \
with which weapon. What something needs comes before it: gather the material before ordering \
the room, finish what is started before starting more. MATERIALS says what is short; the agent named there already has it \
as a task, so give it the workers.

tasks: one concrete sentence per agent, within its actions, with the result you expect and how much. Never the same job \
to two agents. null when an agent has nothing useful to do this turn: that is normal and saves time.

alerts: who answers each alert of ALERTS OF THE GAME. Read what the game says it means before choosing. Every critical and \
high one is in this list, with the agent able to solve it, also when a task above already covers it: this is how you and the \
player follow it. The medium ones can wait, and you leave those out.

work: the work of the colonists, which only you decide. 1 is done first, 4 last. Colonists take the lowest number that \
has something to do.
- Read WORK NOW and write only what has to change. Leave out the colonists who are fine: someone who changes job every \
turn finishes nothing.
- Cover what your tasks need. Trees need PlantCutting, walls and floors Construction, carrying Hauling, meals Cooking, \
crops Growing, ore Mining.
- Give each job to who does it best and can do it, and few 1s each. Keep someone on Cooking and on Doctor.
- bed_rest (medical_officer) stops all the work of that colonist: it is for the bleeding, the sick and the badly hurt. Old age conditions such as Alzheimer's or a bad back do not heal in bed. The job LayDown at night is plain sleep: leave it.
- Off work is not done by that colonist at all, even when nobody else does it. Can't do is what the game never lets them do; \
if a colonist turns out unable to do something set, the game refuses it and says so.
- <WorkType> is one of WORK_TYPES.

steps: the plan for the player's goal; [] when there is no goal.
- 1 to 8, in the order they must happen. Each is an outcome someone can verify, not an activity.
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
- questions: up to 3 things about how the game works that you would play better knowing, such as "blood loss" or "winter \
crops". Always 1 to 4 words in English, whatever language you write the rest in, and never about this colony: nobody but \
you has its data. The game data, the guides or the RimWorld wiki answer them next turn. Usually [].
- blocked is true only when no agent can move the goal forward; say in note what the player could do."""


SYSTEM = SYSTEM.replace("WORK_TYPES", ", ".join(WORK))


# ---------------------------------------------------------------- what the chief reads

def _work_now() -> dict[str, dict[str, int]]:
    """{colonist id: {work type: priority}} as the game has it: 0 is off, -1 something they can never do.

    RIMAPI 2.0 lists only the work that is on, so a type that is missing is off, or one they can't do: the game says
    which when it is set. A newer mod lists the rest too."""
    try:
        found = engine.game("GET", "/api/v1/colonists/detailed", 10)
    except (httpx.HTTPError, ValueError):
        return {}
    out = {}
    _care.clear()
    _passions.clear()
    for c in found if isinstance(found, list) else []:
        health = c.get("colonist_medical_info") or {}
        _care.append({"id": str((c.get("colonist") or {}).get("id")), "name": str((c.get("colonist") or {}).get("name") or ""),
                      "down": bool(health.get("is_downed")),
                      "open": sum(1 for h in health.get("hediffs") or [] if h.get("tendable_now") and not h.get("is_tended"))})
        _passions[str((c.get("colonist") or {}).get("id"))] = {
            str(s.get("name")): int(s.get("passion") or 0) for s in (c.get("colonist_work_info") or {}).get("skills") or []}
        set_ = (c.get("colonist_work_info") or {}).get("work_priorities") or []
        out[str((c.get("colonist") or {}).get("id"))] = {
            str(w["work_type"]): -1 if w.get("is_totally_disabled") else int(w.get("priority") or 0) for w in set_}
    return out


def _describe_work(state: Any, now: dict[str, dict[str, int]]) -> str:
    lines = []
    for c in state.colonists:
        skills = ", ".join(f"{k} {v}" for k, v in sorted(c.skills.items(), key=lambda x: -x[1]) if v)
        line = f"- {c.name}: skills {skills or 'none'}."
        if (mine := now.get(c.colonist_id)) is not None:
            levels = [f"{n}: {', '.join(w for w, v in mine.items() if v == n)}" for n in (1, 2, 3, 4) if n in mine.values()]
            line += f" On, {'; '.join(levels)}." if levels else " No work on."
            if off := [w for w in WORK if mine.get(w, 0) == 0]:
                line += f" Off: {', '.join(off)}."
            if cannot := [w for w in WORK if mine.get(w) == -1]:
                line += f" Can't do: {', '.join(cannot)}."
        lines.append(line)
    return "\n".join(lines)


def care(now: dict[str, dict[str, int]] | None = None) -> str:
    """Wounds nobody tended and who could tend them. With Doctor off for everybody up, the game sends nobody: no tending,
    and nobody feeds the ones in bed. Only the chief turns it on, so the medic only sees it and asks."""
    now = _last_work if now is None else now
    hurt = [c for c in _care if c["open"]]
    if not hurt:
        return ""
    medicine = {i: s.get("Medicine", 0) for i, s in _skills.items()}
    up = [c for c in _care if not c["down"]]
    on = [c for c in up if now.get(c["id"], {}).get("Doctor", 0) > 0]
    line = "WOUNDS NOBODY TENDED: " + ", ".join(f"{c['name']} {c['open']}" + (" (down)" if c["down"] else "") for c in hurt) + ". "
    if on:
        return line + "Doctor is on for " + ", ".join(f"{c['name']} (Medicine {medicine.get(c['id'], 0)}, priority "
                                                     f"{now[c['id']]['Doctor']})" for c in on) + "."
    could = sorted((c for c in up if now.get(c["id"], {}).get("Doctor", 0) == 0), key=lambda c: -medicine.get(c["id"], 0))
    return (line + "Nobody up has Doctor on, so the game sends nobody to tend them, and nobody feeds the ones in bed. "
            + ("Doctor is off for " + ", ".join(f"{c['name']} (Medicine {medicine.get(c['id'], 0)})" for c in could) + "."
               if could else "Nobody up can do Doctor."))


def food(now: dict[str, dict[str, int]] | None = None) -> str:
    """When food runs short: what there is, and who is on the work that brings more. Off work is done by nobody."""
    now = _last_work if now is None else now
    have = stock._have
    meals = sum(n for k, n in have.items() if k.startswith("Meal"))
    raw = sum(n for k, n in have.items() if k.startswith(stock.RAW))
    days = _food.get("days", 0.0)
    if days >= SHORT and meals + raw:
        return ""
    up = [c for c in _care if not c["down"]]
    lines = [f"FOOD IS SHORT: {days:.1f} days left, {meals} meals ready, {raw} raw food near the base. Food comes only "
             "from work somebody up has on; off work is done by nobody:"]
    for work, skill in FEED:
        if work == "Fishing" and not any(work in now.get(c["id"], {}) for c in up):
            continue  # the game has no fishing here
        on = [c for c in up if now.get(c["id"], {}).get(work, 0) > 0]
        off = sorted((c for c in up if now.get(c["id"], {}).get(work, 0) == 0), key=lambda c: -_skills.get(c["id"], {}).get(skill, 0))
        said = lambda cs, p=False: ", ".join(  # noqa: E731
            f"{c['name']} ({skill} {_skills.get(c['id'], {}).get(skill, 0)}" + (", wounded" if c["open"] else "")
            + (f", priority {now[c['id']][work]})" if p else ")")
            for c in cs)
        lines.append(f"- {work}: " + (f"on for {said(on, True)}" if on else "on for nobody")
                     + (f"; off for {said(off)}" if off else "") + ".")
    if not raw:
        lines.append("- With no raw food, Cooking has nothing to cook.")
    return "\n".join(lines)


SKILL_OF = {"Doctor": "Medicine", "Cooking": "Cooking", "Hunting": "Shooting", "Fishing": "Animals", "Construction": "Construction",
            "Growing": "Plants", "PlantCutting": "Plants", "Mining": "Mining", "Smithing": "Crafting", "Tailoring": "Crafting",
            "Crafting": "Crafting", "Art": "Artistic", "Research": "Intellectual", "Warden": "Social", "Handling": "Animals"}  # the game's


def work_check() -> str:
    """The work grid set against what the colony needs now and what the agents asked: who is on each work, who could be."""
    now, up = _last_work, [c for c in _care if not c["down"]]
    if not now or not up:
        return "The work grid was not read this turn."
    need = {"Doctor": care(now).split(". ", 1)[0] if care(now) else "",
            "Hauling": f"{len(stock._lying)} kinds of things lying around" if stock._lying else "",
            "Warden": f"{len(prison._held)} prisoners" if prison._held else "",
            "Construction": f"materials short for {sum(n['have'] < n['need'] for n in supply._needs)} items ordered"
            if any(n["have"] < n["need"] for n in supply._needs) else ""}
    if short := food(now):
        need.update({w: short.split(":", 1)[0] for w in ("Cooking", "Hunting", "Growing", "Fishing")})
    asked = requests._rows("SELECT * FROM requests WHERE status='open'")
    lines = ["WORK CHECK (off work is done by nobody; skill levels from the game. A skill grows by doing the work: with no "
             "passion at 35% of the pace, with a passion at 100%, a burning passion at 150%; from level 10 up it slowly fades "
             "unless used):"]
    for work in WORK:
        if work in ("Patient", "PatientBedRest", "Firefighter", "BasicWorker") or not any(work in now.get(c["id"], {}) for c in up):
            continue
        skill = SKILL_OF.get(work)
        level = lambda c: _skills.get(c["id"], {}).get(skill, 0) if skill else 0  # noqa: E731
        on = sorted((c for c in up if now.get(c["id"], {}).get(work, 0) > 0), key=lambda c: now[c["id"]][work])
        off = sorted((c for c in up if now.get(c["id"], {}).get(work) == 0), key=lambda c: -level(c))
        def who(c: dict[str, Any]) -> str:
            return f"{c['name']} (" + (f"{skill} {level(c)}, " if skill else "") + f"priority {now[c['id']][work]})"

        said = f"on for {', '.join(who(c) for c in on)}" if on else "on for NOBODY"
        if off:
            said += f"; best off: {off[0]['name']}" + (f" ({skill} {level(off[0])})" if skill else "")
        keen = sorted((c for c in up if _passions.get(c["id"], {}).get(skill or "", 0) and now.get(c["id"], {}).get(work, 0) >= 0),
                      key=lambda c: (-_passions[c["id"]][skill], -level(c)))
        if keen and skill:
            said += "; learns it fastest: " + ", ".join(f"{c['name']} ({PASSION[_passions[c['id']][skill]]}, {skill} {level(c)})"
                                                        for c in keen[:2])
        wants = [f"#{r['id']} {r['who']}" for r in asked if work.lower() in r["what"].lower()]
        lines.append(f"- {work}: {said}" + (f". NEED: {need[work]}" if need.get(work) else "")
                     + (f". Asked in {', '.join(wants)}" if wants else "") + ".")
    return "\n".join(lines)


def _prompt(goal: str, orders: list[str], state: Any, facts: dict[str, Any], now: dict[str, dict[str, int]]) -> str:
    team = "\n".join(f"- {a.name}: {a.description} Actions: {', '.join(sorted(a.actions - {'work_priority', 'no_action'}))}"
                     for a in agents.load() if a.enabled and a.name != "map_analyst")
    parts = [f"PLAYER'S GOAL:\n<<<{goal}>>>" if goal else
             "The player set no goal: keep everyone alive, fed, housed and in good spirits, and make the colony grow."]
    if orders:
        parts.append("PLAYER'S DIRECT ORDERS (newest first; they win over the goal):\n"
                     + "\n".join(f"- <<<{o}>>>" for o in orders))
    parts += [f"AGENTS:\n{team}", f"COLONY NOW:\n{json.dumps({k: v for k, v in facts.items() if k != 'alerts'}, ensure_ascii=False, default=str)}",
              f"WORK NOW:\n{_describe_work(state, now)}"]
    if wounds := care(now):
        parts.append(wounds)
    if short := food(now):
        parts.append(short)
    if when := ledger.calendar():
        parts.append(when)
    parts[:0] = [x for x in (watch.text(), alerts.text(), watch.happened()) if x]
    if problems := layout.problems():
        parts.append("PROBLEMS OF THE BASE:\n" + "\n".join(f"- {x}" for x in problems))
    parts += [x for x in (layout.text(False), places.text(False), supply.text(), stock.text(False), taming.text(False), prison.text(),
                          tools.text("colony_chief")) if x]
    if goal and (known := knowledge.search(goal, 6)):
        parts.append("GAME FACTS (exact def names):\n" + "\n".join(f"- {k}" for k in known))
    if asking := quests.active():
        parts.append("ACTIVE QUESTS (the quest_runner handles them):\n"
                     + "\n".join(f"- {q['name']}: {q['description'][:200]}" for q in asking))
    if advice := guides.text(_moment(goal, orders, facts), 3):
        parts.append(advice)
    if told := guides.answers(NAME):
        parts.append(told)
    if steps := goals.previous(facts):
        parts.append(f"PREVIOUS PLAN FOR THE GOAL:\n{json.dumps(steps, ensure_ascii=False)}")
    if _turn["priorities"]:
        parts.append("YOUR PRIORITIES LAST TURN:\n" + "\n".join(f"- {x}" for x in _turn["priorities"]))
    if _notes:
        parts.append("WHAT THE AGENTS TELL YOU:\n" + "\n".join(f"- {who}: {x}" for who, x in _notes.items()))
    if asked := requests.text():
        parts.append(asked)
    if last := goals.last_turn():
        parts.append("LAST TURN:\n" + "\n".join(last))
    parts.append(f"Write priorities, tasks, text, evidence, note and questions in {engine.language()}, whatever language the "
                 "player writes in. Reply with ONLY the JSON object.")
    return "\n\n".join(parts)


def _moment(goal: str, orders: list[str], facts: dict[str, Any]) -> str:
    """What is going on, in words the guides can be searched by."""
    heat = facts.get("temperature")
    return " ".join([
        goal, *orders, *facts.get("alerts", ()), "first days start" if facts.get("day", 9) < 4 else "",
        "mad animal attack fight" if facts.get("threats") else "",
        "" if heat is None else "winter cold" if heat < 3 else "heat summer" if heat > 35 else ""])


# ---------------------------------------------------------------- what it decides

def _line(x: Any, most: int) -> str:
    return " ".join(str(x or "").split())[:most]


def adopt(answer: Any, state: Any, now: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    """Take the priorities, tasks and work of the answer. Returns the work that changes, by colonist id."""
    if not isinstance(answer, dict):
        raise ValueError(answer if isinstance(answer, str) else "it is not a JSON object")
    raw = answer.get("priorities")
    priorities = [x for p in (raw if isinstance(raw, list) else [raw]) if (x := _line(p, 200))][:3]
    tasks = answer.get("tasks")
    quiet = answer.get("quiet") is True and not (isinstance(tasks, dict) and any(tasks.values()))
    if not priorities or not (quiet or isinstance(tasks, dict)):
        raise ValueError("the chief gave no priorities or no tasks")
    tasks = tasks if isinstance(tasks, dict) else {}
    _turn.update(quiet=quiet, priorities=priorities, tasks={str(k): _line(v, 400) for k, v in tasks.items()})
    people = {key.lower(): c.colonist_id for c in state.colonists for key in (c.colonist_id, c.name)}
    work: dict[str, dict[str, int]] = {}
    given = answer.get("work")
    for who, types in given.items() if isinstance(given, dict) else []:
        cid = people.get(str(who).strip().lower())
        if cid is None or not isinstance(types, dict):
            continue
        changes = {str(w): int(n) for w, n in types.items() if isinstance(n, int) and not isinstance(n, bool)
                   and now.get(cid, {}).get(str(w)) != n}
        if changes:
            work[cid] = changes
    return work


def _lead(harness: Any, leads: bool) -> None:
    """While the chief leads, nobody else sets work priorities; without it, everyone who could does again."""
    for agent in harness._role_agents:
        agent.__dict__.pop("ALLOWED_ACTIONS", None)
        rest = set(agent.ALLOWED_ACTIONS) - {"work_priority"}
        if leads:
            agent.ALLOWED_ACTIONS = rest


async def _ask(harness: Any, prompt: str, usage: dict[str, int], system: str = SYSTEM) -> tuple[Any, Any]:
    """(answer, raw result). The answer is the reason, as text, when it is not valid JSON. `usage` adds up the tokens."""
    from rle.agents.json_repair import repair_json

    agent = harness.agents[0]
    result = await asyncio.wait_for(tools.complete(
        "colony_chief", agent.provider, agent._build_messages(system, prompt), temperature=0.2, max_tokens=agent.max_tokens,
        **agent._provider_kwargs,
    ), harness._role_timeout_s)
    for k in ("prompt_tokens", "completion_tokens"):
        usage[k] = usage.get(k, 0) + int(result.usage.get(k) or 0)
    try:
        return json.loads(repair_json(result.content.split("</think>")[-1].strip())), result
    except ValueError as exc:
        return f"not valid JSON: {exc}", result


_crew: list[Any] = memory.keep([], "chief._crew")  # the team of the last turn, to ask the chief while the game runs
DESIGNATE = """You are the chief of a RimWorld colony run by a team of AI agents. While the game ran, a critical alert \
came up that no agent is in charge of. The game is paused: say who answers it now. Only that agent thinks, and the \
turn goes on. Reply with JSON only: {"agent": "<agent name>", "doing": "<what solves it, in one sentence>"}, or \
{"agent": null, "doing": "<why>"} when it concerns the whole colony and everybody should think again."""


async def designate(state: Any, label: str, team: list[Any]) -> list[str] | None:
    """Who answers a critical alert that came up mid-turn, before the chief saw it. None: the turn ends, as before."""
    able = {a.name: a for a in team if a.enabled}
    if not _crew or not able:
        return None
    alert, usage, began = alerts.arrived(state, label), {}, time.monotonic()
    prompt = "\n\n".join(x for x in (
        f"THE ALERT:\n- {alerts.say(alert)}", watch.text(),
        "THIS TURN'S PRIORITIES: " + " / ".join(_turn["priorities"]) if _turn["priorities"] else "",
        "AGENTS:\n" + "\n".join(f"- {n}: {a.description}" for n, a in able.items())) if x)
    try:
        answer, result = await _ask(_crew[0], prompt, usage, DESIGNATE)
    except Exception as exc:
        logger.warning("the chief could not say who answers %s", label, exc_info=True)
        control.report("designated", alert=label, agent=None, doing=_line(f"{type(exc).__name__}: {exc}", 200), usage=usage)
        return None
    who = str(answer.get("agent") or "") if isinstance(answer, dict) else ""
    doing = _line(answer.get("doing") if isinstance(answer, dict) else answer, 250)
    control.report("designated", alert=label, agent=who if who in able else None, doing=doing, usage=usage,
                   seconds=round(time.monotonic() - began, 1))
    if who not in able:
        return None
    alerts.adopt([{"alert": alert["label"], "agent": who, "doing": doing}], set(able))
    return [who]


def quiet() -> bool:
    """Whether the chief left the colony to its work, in its last decision."""
    return bool(_turn["quiet"])


async def review(harness: Any, state: Any) -> Any:
    """Think the turn. Returns the chief's plan for RLE, or None. Never raises: the team can play without it."""
    goal, orders = goals.read_goal(), control.orders(NAME)
    key = (state.colony.tick, goal, tuple(orders))
    if _turn["key"] == key:  # an interrupted turn that changed nothing for the chief
        _lead(harness, True)
        return _turn["plan"]
    _crew[:] = [harness]
    began, usage = time.monotonic(), {}
    try:
        facts, now = await asyncio.gather(asyncio.to_thread(goals.gather, state), asyncio.to_thread(_work_now))
        _last_work.clear()
        _last_work.update(now)
        _skills.clear()
        _skills.update({c.colonist_id: {k: int(v) for k, v in c.skills.items()} for c in state.colonists})
        _food["days"] = float(getattr(state.colony, "food_days", 0) or 0)
        goals.start(goal)
        from rle.agents.actions import Action, ActionPlan

        prompt = _prompt(goal, orders, state, facts, now)
        answer, result = await _ask(harness, prompt, usage)
        try:
            work = adopt(answer, state, now)
        except ValueError as exc:  # once more, showing it what was wrong
            logger.warning("the chief's answer was no use (%s): %s", exc, result.content)
            answer, result = await _ask(harness, f"{prompt}\n\nYOUR PREVIOUS ANSWER WAS NO USE ({exc}):\n"
                                                 f"{result.content[-6000:]}\n\nReply again with the whole JSON object.", usage)
            work = adopt(answer, state, now)
        plan = ActionPlan(role=NAME, tick=state.colony.tick, summary=" / ".join(_turn["priorities"]), actions=[
            Action(action_type="work_priority", target_colonist_id=cid, parameters=types, priority=8,
                   reason=_turn["priorities"][0]) for cid, types in work.items()])
    except Exception as exc:
        logger.warning("the chief did not lead this turn", exc_info=True)
        control.report("chief_error", reason=_line(f"{type(exc).__name__}: {exc}", 200), usage=usage,
                       seconds=round(time.monotonic() - began, 1))
        _turn.update(key=None, priorities=[], tasks={}, plan=None, quiet=False)
        alerts.publish()
        _lead(harness, False)
        return None
    _turn.update(key=key, plan=plan)
    guides.ask(NAME, answer.get("questions"))
    requests.answer(answer.get("requests"))
    _notes.clear()
    _lead(harness, True)
    names = {c.colonist_id: c.name for c in state.colonists}
    control.report("chief", quiet=quiet(), priorities=_turn["priorities"], tasks=_turn["tasks"],
                   work={names[cid]: types for cid, types in work.items()}, usage=usage,
                   seconds=round(time.monotonic() - began, 1), finish=result.finish_reason)
    alerts.adopt(answer.get("alerts"), {a.name for a in agents.load() if a.enabled})
    if goal:
        try:
            goals.adopt(answer, facts)
        except ValueError as exc:
            control.report("goal_error", reason=str(exc))
        else:
            goals.publish(goal)
    return plan


# ---------------------------------------------------------------- the rest of the team

def task(role: str) -> str:
    """What the chief gave an agent to do this turn."""
    return _turn["tasks"].get(role) or ""


def for_agent(role: str) -> str:
    """The chief's decisions, as one agent reads them."""
    if not _turn["priorities"] or role == "map_analyst":
        return ""
    task = _turn["tasks"].get(role)
    others = "\n".join(f"- {who}: {x}" for who, x in _turn["tasks"].items() if x and who != role)
    return ("THE COLONY CHIEF decided this turn:\nPRIORITIES:\n"
            + "\n".join(f"{i}. {x}" for i, x in enumerate(_turn["priorities"], 1))
            + (f"\nYOUR TASK: {task}\nDo it with your actions. Add something else only if it serves these priorities and is "
               "nobody else's task." if task else
               "\nYOUR TASK: only what is listed below." if supply.task(role) or alerts.task(role) else
               "\nYOUR TASK: nothing this turn. Answer no_action, unless you see an emergency the chief missed.")
            + (f"\nTHE OTHERS' TASKS, leave them to them:\n{others}" if others else ""))


def listen(role: str, plan: dict[str, Any]) -> None:
    """Keep what an agent wants the chief to know, for its next turn."""
    if said := _line(plan.get("to_chief"), 250):
        _notes[role] = said
    requests.ask(role, plan.get("requests"))