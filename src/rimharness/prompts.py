"""What this harness adds to every agent prompt: goal, player orders, game facts and answers.

Called from RLE (harness/felix/agents/base_role.py). If anything fails here the turn goes on without it.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from rimharness import DATA, control, knowledge

logger = logging.getLogger("rimharness")
GOAL = DATA / "goal.txt"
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


def read_goal() -> str:
    try:
        return GOAL.read_text(encoding="utf-8-sig").strip()[:2000]
    except OSError:
        return ""


def write_goal(text: str) -> None:
    GOAL.parent.mkdir(parents=True, exist_ok=True)
    GOAL.write_text(text, encoding="utf-8")


def extend(role: str) -> str:
    """Text appended to the prompt of one agent."""
    try:
        return _extend(role)
    except Exception:
        logger.warning("could not extend the prompt", exc_info=True)
        return ""


def _extend(role: str) -> str:
    p: list[str] = []
    goal, orders = read_goal(), control.orders(role)
    if goal:
        p.append(
            "PLAYER'S GOAL (set by the human player, may change between turns). It outranks the default "
            "playbook and your usual priorities. Do whatever your role can do to advance it using ALLOWED "
            "ACTIONS only, keep colonists alive, and say in your summary how this turn advances it or what "
            f"blocks it:\n<<<{goal}>>>"
        )
    if orders:
        p.append(
            "PLAYER'S DIRECT ORDERS (newest first; a newer order wins over an older one and over the goal). "
            "If your role can carry one out, do it THIS turn unless it is already done, and say so in your "
            "summary. If it is impossible, say why:\n" + "\n".join(f"- <<<{o}>>>" for o in orders)
        )
    found = knowledge.facts(BASICS) if role == "construction_planner" else []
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
        f'Write every "reason" and the "summary" in {os.environ.get("RIMHARNESS_LANGUAGE", "English")}. Keep JSON '
        "keys, action types, def names and work types exactly as given, in English."
    )
    return "\n\n" + "\n\n".join(p) + "\n"


def receive(role: str, plan: dict[str, Any]) -> None:
    """Keep the questions of an agent so its next prompt answers them."""
    asked = plan.get("questions")
    asked = asked if isinstance(asked, list) else []
    _questions[role] = [str(x).strip()[:120] for x in asked if str(x).strip()][:3]
