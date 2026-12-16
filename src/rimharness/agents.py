"""The team: RLE's seven agents plus your own, each editable as a small text file.

A file in data/agents/ creates an agent or replaces a built-in one with the same name:

    ---
    name: animal_keeper
    description: Keeps the animals fed and tame.
    actions: work_priority, growing_zone
    sees: colonists, zones, resources
    enabled: yes
    ---
    You look after the colony's animals. ...

Changes apply from the next turn; deleting a file restores the built-in agent.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import Any

from rimharness import DATA, memory

logger = logging.getLogger("rimharness")
FOLDER = DATA / "agents"
ACTIONS = {
    "work_priority", "blueprint", "room", "growing_zone", "stockpile_zone", "designate_area", "draft", "move",
    "research_target", "research_stop", "job_assign", "time_assignment", "bed_rest", "tend", "toggle_power",
    "craft", "demolish", "floor", "attack", "equip", "tame", "furnish", "capture", "rescue",
    "prisoner", "give", "unforbid", "cancel_plan", "remove_zone", "move_building", "no_action",
}
CRAFTERS = ("resource_manager", "medical_officer", "defense_commander")  # RLE's agents that may also order crafting
SEES = ("colonists", "resources", "research", "threats", "weather", "power", "factions", "alerts", "structures",
        "zones", "rooms", "ores")
BUILTIN = {  # name -> (display name, color, description)
    "map_analyst": ("Map", "cyan", "Runs first and tells the others where to build, farm and mine."),
    "resource_manager": ("Resources", "green", "Food, farming, animals, hauling, mining, storage and clothes."),
    "defense_commander": ("Defense", "red", "Arms colonists and sends them against whatever attacks."),
    "research_director": ("Research", "#b48eff", "Chooses research and who does it."),
    "social_overseer": ("Mood", "yellow", "Mood, recreation and schedules."),
    "construction_planner": ("Construction", "orange1", "Rooms, furniture, workbenches and repairs."),
    "medical_officer": ("Medical", "bright_white", "Doctors, patients and rest."),
}
COLORS = ("#8fd694", "#d6a18f", "#8fb7d6", "#d68fc4", "#d6d08f")


@dataclass(frozen=True)
class Agent:
    name: str
    description: str = ""
    actions: frozenset[str] = field(default_factory=frozenset)
    sees: tuple[str, ...] = ()
    enabled: bool = True
    instructions: str = ""
    edited: bool = False  # comes from a file
    display: str = ""  # title on the screen when it is not a built-in
    color: str = ""

    @property
    def builtin(self) -> bool:
        return self.name in BUILTIN

    @property
    def title(self) -> str:
        if self.builtin:
            return BUILTIN[self.name][0]
        return self.display or self.name.replace("_", " ").capitalize()


@cache
def _classes() -> dict[str, Any]:
    from rle.harness.felix.agents import _ROLE_AGENTS

    _ROLE_AGENTS["construction_planner"].ALLOWED_ACTIONS |= {"demolish", "floor", "furnish", "cancel_plan", "move_building"}
    _ROLE_AGENTS["defense_commander"].ALLOWED_ACTIONS |= {"attack", "equip", "capture", "prisoner", "rescue"}
    _ROLE_AGENTS["medical_officer"].ALLOWED_ACTIONS |= {"rescue"}
    _ROLE_AGENTS["social_overseer"].ALLOWED_ACTIONS |= {"prisoner"}
    _ROLE_AGENTS["resource_manager"].ALLOWED_ACTIONS |= {"tame", "unforbid", "remove_zone"}
    for name in CRAFTERS:
        _ROLE_AGENTS[name].ALLOWED_ACTIONS = _ROLE_AGENTS[name].ALLOWED_ACTIONS | {"craft"}
    return dict(_ROLE_AGENTS)


@cache
def original(name: str) -> Agent:
    cls = _classes()[name]
    return Agent(name, BUILTIN[name][2], frozenset(cls.ALLOWED_ACTIONS), (), True, cls._get_role_description(None))


# Agents that ship with the harness instead of coming from RLE. A file in data/agents with the
# same name replaces one.
EXTRA: dict[str, Agent] = {
    "quest_runner": Agent(
        name="quest_runner",
        description="Reads the active quests, judges which are worth it and resolves them.",
        actions=frozenset({"move", "draft", "craft", "job_assign", "give", "no_action"}),
        sees=("colonists", "threats", "alerts", "resources"),
        instructions=(
            "You handle the colony's quests. The ACTIVE QUESTS section of your prompt lists what the game is "
            "asking right now. Judge each one first: its reward against what it costs the colony (items you "
            "must give, fighting risk, hours left), and skip the ones that are not worth it, saying why in "
            "your summary. Resolve the ones that are: move or draft pawns when the quest needs someone there or "
            "fighting, craft what it asks when a workbench can make it, and say in your summary what you did "
            "with each quest. When somebody asks for items and it is worth it, give sends a colonist to carry what "
            "they ask for: the colony's stock goes down by it. Not every quest is good for the colony: a quest "
            "may ask for what you need yourselves. If give says it cannot, say in your summary what to hand over "
            "so the player does it."
        ),
        display="Quests",
        color="#e8b15c",
    ),
}


# ---------------------------------------------------------------- files

def render(a: Agent) -> str:
    sees = f"sees: {', '.join(a.sees)}\n" if a.sees or not a.builtin else ""
    return (f"---\nname: {a.name}\ndescription: {a.description}\nactions: {', '.join(sorted(a.actions))}\n{sees}"
            f"enabled: {'yes' if a.enabled else 'no'}\n---\n{a.instructions.strip()}\n")


def parse(text: str) -> tuple[Agent, list[str]]:
    """(agent, problems). Only an agent without problems may be saved."""
    m = re.match(r"\s*---\s*\n(.*?)\n---\s*\n?(.*)", text.replace("\r\n", "\n"), re.S)
    if not m:
        return Agent(""), ["it must start with a block between two --- lines"]
    meta = {k.strip().lower(): v.strip() for k, _, v in (x.partition(":") for x in m[1].splitlines()) if k.strip()}

    def items(key: str) -> list[str]:
        return [x.strip() for x in meta.get(key, "").strip("[]").split(",") if x.strip()]

    name, body, actions, sees = meta.get("name", ""), m[2].strip(), items("actions"), items("sees")
    problems = []
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", name):
        problems.append("name: use 2 to 31 lowercase letters, digits or _, starting with a letter")
    if bad := [a for a in actions if a not in ACTIONS]:
        problems.append(f"unknown actions: {', '.join(bad)}. Valid: {', '.join(sorted(ACTIONS))}")
    if bad := [s for s in sees if s not in SEES]:
        problems.append(f"unknown sees: {', '.join(bad)}. Valid: {', '.join(SEES)}")
    if not body:
        problems.append("the instructions are empty")
    if not actions:
        problems.append("it needs at least one action")
    enabled = meta.get("enabled", "yes").lower() not in ("no", "false", "0", "off")
    return Agent(name, meta.get("description", ""), frozenset(actions) | {"no_action"}, tuple(sees), enabled, body,
                 True), problems


def load() -> list[Agent]:
    """The whole team, built-in agents first. Broken files are skipped."""
    files: dict[str, Agent] = {}
    for f in sorted(FOLDER.glob("*.md")) if FOLDER.is_dir() else []:
        try:
            a, problems = parse(f.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError):
            continue
        if problems:
            logger.warning("ignoring %s: %s", f.name, "; ".join(problems))
        else:
            files[a.name] = a
    return ([files.pop(n, None) or original(n) for n in BUILTIN]
            + [files.pop(n, None) or a for n, a in EXTRA.items()]
            + list(files.values()))


def look(team: list[Agent]) -> dict[str, tuple[str, str]]:
    """{name: (title, color)} for the screen."""
    own = [a.name for a in team if not a.builtin]
    return {"colony_chief": ("Chief", "#ff8fd0")} | {a.name: (a.title, BUILTIN[a.name][1] if a.builtin
                     else (a.color or COLORS[own.index(a.name) % len(COLORS)]))
            for a in team if a.enabled}


def save(a: Agent, old_name: str = "") -> None:
    FOLDER.mkdir(parents=True, exist_ok=True)
    _file(a.name).write_text(render(a), encoding="utf-8")
    if old_name and old_name != a.name:
        delete(old_name)


def save_text(text: str, old_name: str = "") -> list[str]:
    """Save an edited definition, or say what is wrong with it."""
    a, problems = parse(text)
    if a.name in {x.name for x in load()} - {old_name}:
        problems.append(f"there is already an agent named {a.name}")
    if old_name in BUILTIN and a.name != old_name:
        problems.append("a built-in agent keeps its name; create a new one instead")
    if not problems:
        save(a, old_name)
    return problems


def delete(name: str) -> None:
    """Remove your own agent, or restore a built-in one."""
    _file(name).unlink(missing_ok=True)


def toggle(a: Agent) -> None:
    new = replace(a, enabled=not a.enabled)
    if a.builtin and replace(new, edited=False) == original(a.name):
        delete(a.name)
    else:
        save(new)


def _file(name: str) -> Path:
    return FOLDER / f"{name}.md"


DRAFT = f"""Write the definition of one AI agent that helps run a RimWorld colony, from the player's request. Reply \
with ONLY the file, in exactly this format:

---
name: animal_keeper
description: One short sentence.
actions: work_priority, growing_zone
sees: colonists, zones, resources
enabled: yes
---
Instructions for the agent, in second person: its job, its priorities in order, when to act, and what to leave to \
others. 5 to 12 lines, concrete.

Valid actions (choose only the needed ones): {', '.join(sorted(ACTIONS))}
Valid sees (choose only the needed ones): {', '.join(SEES)}
An agent can do nothing beyond those actions: if the request needs more, say so in its description."""


# ---------------------------------------------------------------- inside RLE

_built: dict[str, Agent] = memory.keep({}, "agents._built")


def _section(state: Any, name: str) -> Any:
    source = {"structures": "structures", "zones": "zones", "rooms": "rooms", "ores": "ore_deposits"}
    v = getattr(state.map, source[name]) if name in source else getattr(state, name)
    if isinstance(v, list):
        return [x.model_dump() for x in v[:150]]
    return v.model_dump() if v is not None else None


def role_class(a: Agent) -> type:
    """An RLE role agent that follows the definition."""
    from rle.harness.felix.agents.base_role import RimWorldRoleAgent

    base = _classes()[a.name] if a.builtin else RimWorldRoleAgent

    def filter_game_state(self: Any, state: Any) -> dict[str, Any]:
        out = base.filter_game_state(self, state) if a.builtin else {"colony": state.colony.model_dump()}
        return {**out, **{s: _section(state, s) for s in a.sees if s not in out}}

    members: dict[str, Any] = {
        "ROLE_NAME": a.name, "ALLOWED_ACTIONS": set(a.actions), "filter_game_state": filter_game_state,
        "_get_role_description": lambda self: a.instructions,
    }
    if not a.builtin:
        members["_get_task_description"] = lambda self: a.description or "Do your job for the colony."
    return type(base)(f"Own_{a.name}", (base,), members)


def _template(team: list[Any]) -> Any:
    """The agent whose provider and helix the rebuilt roles copy from."""
    wanted = ("provider", "_helix", "_provider_kwargs", "_no_think")
    return next((x for x in team if all(hasattr(x, a) for a in wanted)), team[0])


def refresh(harness: Any) -> None:
    """Bring RLE's team in line with the files. Called at the start of every turn."""
    wanted = {a.name: a for a in load() if a.enabled}
    if not any(n != "map_analyst" for n in wanted):
        logger.warning("every agent is off: keeping the current team")
        return
    current = {a.ROLE_NAME: a for a in harness._agents}
    if not _built:
        _built.update({n: original(n) for n in current if n in BUILTIN})
    if wanted == {n: a for n, a in _built.items() if n in current}:
        return
    model = _template(harness._agents)
    team = []
    for name, a in wanted.items():
        agent = current.get(name)
        if agent is None or _built.get(name) != a:
            agent = role_class(a)(name, model.provider, model._helix, spawn_time=0.0, velocity=1.0)
            agent.set_provider_kwargs(**model._provider_kwargs)
            agent.set_no_think(model._no_think)
            harness.spoke_manager.remove_spoke(name)
            agent.attach_spoke(harness.spoke_manager.create_spoke(name, agent=agent))
        team.append(agent)
    for gone in current.keys() - wanted.keys():
        harness.spoke_manager.remove_spoke(gone)
    harness._agents = team
    harness._map_analyst = next((x for x in team if x.ROLE_NAME == "map_analyst"), None)
    harness._role_agents = [x for x in team if x.ROLE_NAME != "map_analyst"]
    _built.clear()
    _built.update(wanted)
