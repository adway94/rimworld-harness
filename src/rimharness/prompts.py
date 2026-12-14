"""What this harness adds to every agent prompt: goal, player orders, game facts and answers.

Called from RLE (harness/felix/agents/base_role.py). If anything fails here the turn goes on without it.
"""

from __future__ import annotations

import logging
from typing import Any

from rimharness import agents, chief, control, engine, goals, knowledge, layout, quests, stock, supply

logger = logging.getLogger("rimharness")
MAX_FACTS = 7000  # characters per agent: about 2K tokens

# Basic buildings the construction planner always has at hand.
BASICS = [
    "Wall", "Door", "Bed", "DoubleBed", "SleepingSpot", "Campfire", "TorchLamp", "StandingLamp", "FueledStove",
    "ElectricStove", "ButcherSpot", "TableButcher", "Table1x2c", "Table2x2c", "Stool", "DiningChair",
    "SimpleResearchBench", "HiTechResearchBench", "CraftingSpot", "TableStonecutter", "HandTailoringBench",
    "FueledSmithy", "HorseshoesPin", "Shelf", "Heater", "PassiveCooler", "Cooler", "WoodFiredGenerator",
    "SolarGenerator", "WindTurbine", "Battery", "PowerConduit", "Sandbags", "Barricade", "TrapSpike",
    "Turret_MiniTurret", "Grave",
]
_questions: dict[str, list[str]] = {}


def extend(role: str) -> str:
    """Text appended to the prompt of one agent."""
    try:
        return _extend(role)
    except Exception:
        logger.warning("could not extend the prompt", exc_info=True)
        return ""


def _extend(role: str) -> str:
    p: list[str] = []
    goal, orders = goals.read_goal(), control.orders(role)
    if goal:
        p.append(goals.for_agent(role))
    if orders:
        p.append(
            "PLAYER'S DIRECT ORDERS (newest first; a newer order wins over an older one and over the goal). "
            "If your role can carry one out, do it THIS turn unless it is already done, and say so in your "
            "summary. If it is impossible, say why:\n" + "\n".join(f"- <<<{o}>>>" for o in orders)
        )
    if led := chief.for_agent(role):
        p.append(led)
    if get := supply.task(role):
        p.append(get)
    if role == "quest_runner" and (asking := quests.active()):
        p.append("ACTIVE QUESTS (the game is asking these right now):" + "".join(
            f"\n- {q['name']} [{q['type']}] state {q['state']}"
            + (f", reward {q['reward']}" if q["reward"] else "")
            + (f", expires in {q['hours_left']:.0f} h" if isinstance(q["hours_left"], (int, float)) else "")
            + f"\n  {q['description']}" for q in asking))
    if role != "map_analyst":
        can = next((a.actions for a in agents.load() if a.name == role), frozenset())
        if have := stock.text("craft" in can):
            p.append(have)
        if can & {"room", "blueprint", "stockpile_zone"} and (base := layout.text(bool(can & {"room", "blueprint"}))):
            p.append(base)
        if can & {"room", "blueprint"} and (account := supply.text()):
            p.append(account)
    if failed := goals.last_failures():
        p.append("FAILED ORDERS OF THE LAST TURNS (the game refused them, for the reason given; "
                 "another approach may work):\n" + "\n".join(failed))
    found = [f + ("; NOT RESEARCHED YET" if layout.locked(f.split(" ")[0]) else "")
             for f in (knowledge.facts(BASICS) if role == "construction_planner" else [])]
    for o in orders[:3]:
        found += knowledge.search(o, 4)
    if goal:
        found += knowledge.search(goal, 6)
    text = ""
    for f in dict.fromkeys(found):
        if len(text) + len(f) > MAX_FACTS:
            break
        text += f"- {f}\n"
    if text:
        p.append("GAME FACTS (from this game's own data files; trust them over memory, use these exact "
                 "def names):\n" + text)
    if _questions.get(role):
        t = "ANSWERS TO YOUR QUESTIONS FROM LAST TURN (game data lookup):\n"
        for q in _questions[role]:
            hits = knowledge.search(q, 4)
            t += f"Q: {q}\n" + ("".join(f"- {x}\n" for x in hits) or "- nothing found in the game data\n")
        p.append(t)
    p.append(
        "If you are unsure about an object, cost, size, plant, recipe or research, do not guess: add an optional "
        'top-level key "questions": ["short keywords", ...] (max 3) next to "actions". The game data for them '
        "arrives next turn."
    )
    p.append(
        f'Write every "reason" and the "summary" in {engine.language()}. Keep JSON '
        "keys, action types, def names and work types exactly as given, in English."
    )
    return "\n\n" + "\n\n".join(p) + "\n"


def receive(role: str, plan: dict[str, Any]) -> None:
    """Keep the questions of an agent so its next prompt answers them, and what it tells the chief."""
    chief.listen(role, plan)
    asked = plan.get("questions")
    asked = asked if isinstance(asked, list) else []
    _questions[role] = [str(x).strip()[:120] for x in asked if str(x).strip()][:3]
