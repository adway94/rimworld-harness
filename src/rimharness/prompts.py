"""What this harness adds to every agent prompt: goal, player orders, game facts and answers.

Called from RLE (harness/felix/agents/base_role.py). If anything fails here the turn goes on without it.
"""

from __future__ import annotations

import logging
from typing import Any

from rimharness import agents, alerts, chief, control, engine, goals, guides, knowledge, layout, ledger, places, prison, quests, requests, stock, supply, taming, tools, watch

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


def extend(role: str) -> str:
    """Text appended to the prompt of one agent."""
    try:
        return _extend(role)
    except Exception:
        logger.warning("could not extend the prompt", exc_info=True)
        return ""


def _extend(role: str) -> str:
    can = next((a.actions for a in agents.load() if a.name == role), frozenset())
    p = [x for x in (watch.text(), watch.happened()) if x] if can & {"attack", "draft", "tend"} else []
    if now := watch.alarm_text(role):
        p.insert(0, now)
    if "equip" in can and (arms := watch.armory()):
        p.append(arms)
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
    if role != "map_analyst":
        p.append("\n".join(x for x in (requests.benches(role), requests.for_agent(role), requests.HOW) if x))
    if answer := alerts.task(role):
        p.append(answer)
    if get := supply.task(role):
        p.append(get)
    if role == "quest_runner" and (asking := quests.active()):
        p.append("ACTIVE QUESTS (the game is asking these right now):" + "".join(
            f"\n- {q['name']} [{q['type']}] state {q['state']}"
            + (f", reward {q['reward']}" if q["reward"] else "")
            + (f", expires in {q['hours_left']:.0f} h" if isinstance(q["hours_left"], (int, float)) else "")
            + f"\n  {q['description']}" for q in asking))
        if "give" in can and (them := quests.visitors()):
            p.append(them)
    if hint := tools.text(role):
        p.append(hint)
    if role != "map_analyst" and layout._researched:  # they asked themselves "is it researched?" over a thousand times a night
        done = sorted(layout._researched[0])
        p.append(f"RESEARCH DONE ({len(done)}): " + (", ".join(done) or "nothing yet") + ". Anything else is not researched.")
    if role == "defense_commander" and (size := ledger.raids()):
        p.append(size)
    if role in ("resource_manager", "construction_planner") and (bad := stock.spoiling()):
        p.append(bad)
    if role in ("resource_manager", "construction_planner") and (when := ledger.calendar()):
        p.append(when)
    if role == "resource_manager" and (seen := ledger.trends()):
        p.append(seen + "\nIf a number heads for trouble within days, tell the chief with to_chief: the risk, when, and what to do.")
    if "growing_zone" in can and (short := chief.food()):
        p.append(short + "\nOnly the chief sets work: if somebody must hunt, grow or cook, tell it with to_chief, and why.")
    if "tend" in can and (wounds := chief.care()):
        p.append(wounds + " Only the chief sets work: if Doctor has to be on for somebody, tell it with to_chief, and why.")
    if role != "map_analyst":
        if "tame" in can and (animals := taming.text()):
            p.append(animals)
        if can & {"capture", "prisoner"} and (jail := prison.text()):
            p.append(jail)
        if have := stock.text("craft" in can, "unforbid" in can):
            p.append(have)
        if can & {"room", "blueprint", "stockpile_zone"} and (base := layout.text(bool(can & {"room", "blueprint"}))):
            p.append(base)
        if "furnish" in can and (kinds := places.text(True)):
            p.append(kinds)
        if can & {"room", "blueprint"} and (account := supply.text()):
            p.append(account)
    if role != "map_analyst" and (done := goals.ordered(role)):
        p.append(done)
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
    if (task := chief.task(role)) and (advice := guides.text(" ".join([task, *orders[:1]]), 2)):
        p.append(advice)
    if told := guides.answers(role):
        p.append(told)
    p.append(
        "If you are unsure about an object, cost, recipe or research, or about how something is done well, do not guess. "
        "Numbers you need now (costs, stock, skills, ground) your tools answer before you answer, if you have them. For the "
        'rest add an optional top-level key "questions": ["short keywords in English", ...] (max 3) next to "actions". The game '
        "data, the guides and, when they do not know, the RimWorld wiki answer them next turn. To ask "
        'the wiki directly write "wiki:" and the name of one thing, in one to three words, such as "wiki: herbal medicine": it '
        "finds pages by their name, not sentences. Ask about how the game works, never about this colony: you have its data "
        "already. Ask only what would change your orders."
    )
    p.append(
        f'Write every "reason" and the "summary" in {engine.language()}, whatever language the player writes in. Keep JSON '
        "keys, action types, def names and work types exactly as given, in English."
    )
    return "\n\n" + "\n\n".join(p) + "\n"


def receive(role: str, plan: dict[str, Any]) -> None:
    """Keep the questions of an agent so its next prompt answers them, and what it tells the chief."""
    chief.listen(role, plan)
    guides.ask(role, plan.get("questions"))
