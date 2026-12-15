"""Pretend pieces of a colony shared by the offline tests."""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from rich.text import Text
from textual.widgets import RichLog, Static

from rimharness import (
    agents, alerts, chief, control, engine, games, goals, guides, help, history, knowledge, layout, memory, models, prompts, quests,
    screens, stock, supply, taming, watch, wiki,
)
from rimharness.app import MODES, HarnessApp, Picker, model_rows


def put(folder: Path, push: int = 0, paused: bool = False, *orders: tuple[int, str] | tuple[int, str, str]) -> None:
    engine.write_json(folder / "control.json", {
        "push": push, "paused": paused,
        "orders": [{"id": o[0], "text": o[1], "mode": o[2] if len(o) > 2 else "queue"} for o in orders]})


def kinds(folder: Path) -> list[str]:
    return [e["kind"] for e in engine.Tail(folder / "harness.jsonl").read()]


def scenario(folder: Path, *later: tuple[int, str, str], role: str = "defense_commander") -> tuple[list[list[str]], float]:
    """Turn 1 starts with order 1 in force and 2 arriving queued; `later` lands while it thinks.

    Returns what the agents saw in each attempt and how long the wait after the turn took.
    """
    seen: list[list[str]] = []

    async def pause() -> None: ...

    async def think() -> None:
        seen.append(control.orders(role))
        if len(seen) == 1:
            put(folder, 0, False, (1, "old"), (2, "queued"), *later)
        await asyncio.sleep(1.2)
        seen.append(control.orders())

    async def go() -> float:
        put(folder, 0, False, (1, "old"))
        await control.turn(think, 0)
        t = time.monotonic()
        await control.wait(2, pause)
        return time.monotonic() - t

    return seen, asyncio.run(go())


FACTS = {"day": 3, "colonists": [{}, {}, {}], "stored": {"wood": 120}, "buildings": {"Bed": 2},
         "enclosed_rooms": [{"role": "bedroom", "size": 25, "beds": 2}], "zones": [],
         "research": {"finished": ["Electricity"]}}


class Bench:
    """The workbench part of the game: a stove and a butcher table."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from rimharness import stock

        self.calls: list[tuple[str, str, dict | None]] = []
        self.bills: list[dict] = []
        monkeypatch.setattr(stock, "_ask", self.ask)

    def ask(self, method: str, path: str, body: dict | None = None) -> object:
        if method != "GET":
            self.calls.append((method, path.split("/")[-1], body))
            return {}
        if "work-tables" in path:
            return [{"id": 1, "thing_def": "FueledStove", "bills_count": 3}, {"id": 2, "thing_def": "FueledStove", "bills_count": 0},
                    {"id": 3, "thing_def": "TableButcher", "bills_count": 0}]
        if "buildings/recipes" in path:
            return [{"def_name": "ButcherCorpseFlesh", "products": []}] if "id=3" in path else [
                {"def_name": "Make_Pemmican", "products": [{"thing_def": "Pemmican", "count": 16}]}]
        if "item/recipes" in path:
            if "Nonsense" in path:
                raise ValueError("not found")
            return {"recipes": [{"produced_at": [{"def_name": "FueledStove" if "Lavish" in path else "FueledSmithy"}]}]}
        return self.bills if "id=1" in path else []


class Ground:
    """The map part of the game: flat soil, what stands on it, the plans and the people."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from rimharness import sites

        self.stands: list[tuple[str, int, int]] = []
        self.plans: dict[tuple[int, int], str] = {}
        self.people: dict[str, tuple[int, int]] = {}
        self.floors: set[tuple[int, int]] = set()
        self.extra: dict[tuple[int, int], str] = {}  # something else lying on a cell
        self.removed: list[tuple[str, int, int]] = []
        self.rotations: dict[tuple[str, int, int], int] = {}
        monkeypatch.setattr(engine, "game", self.game)
        monkeypatch.setattr(knowledge, "facts", lambda names: [])
        layout._size.cache_clear()

    def game(self, method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if "terrain" in path:
            grid = [n for i in range(120 * 120) for n in (1, int((i % 120, i // 120) in self.floors))]
            return {"width": 120, "height": 120, "palette": ["Soil", "WoodPlankFloor"], "grid": grid}
        if method == "POST" and "check-zone" not in path:
            if "blueprint" in path:
                self.plans |= {(f["rel_x"], f["rel_z"]): f["def_name"] for f in body["blueprint"]["floors"] if "Floor" in f["def_name"]}
            else:
                self.removed.append((path.split("/")[-2], body["point_a"]["x"], body["point_a"]["z"]))
            return {}
        if "things-at" in path:
            c = (body["position"]["x"], body["position"]["z"])
            return [{"def_name": n} for n in ("Plant_Grass", self.extra.get(c), self.plans.get(c) and f"Blueprint_{self.plans[c]}") if n]
        if "buildings" in path:
            return [{"def": d, "position": {"x": x, "z": z}, "size": {"x": 1, "z": 1},
                     "rotation": self.rotations.get((d, x, z), 0)} for d, x, z in self.stands]
        if "colonists" in path:
            return [{"name": n, "position": {"x": x, "z": z}} for n, (x, z) in self.people.items()]
        return {"map_width": 120, "ores": {}} if "ore" in path else {"issues": {}}

    def order(self, **params: object) -> dict[tuple[int, int], str]:
        """Order a room and let the game note the plan, which erases the one it finds on the same cell."""
        b = layout.room(params)
        new = {(b["position"]["x"] + x["rel_x"], b["position"]["z"] + x["rel_z"]): x["def_name"] for x in b["blueprint"]["buildings"]}
        self.plans |= new
        return new

    def build(self) -> None:
        self.stands += [(d, *c) for c, d in self.plans.items()]
        self.plans = {}


class Crew:
    """A harness with one agent that answers as the chief."""

    _role_timeout_s = 5

    def __init__(self, answer: str) -> None:
        class Role:
            ALLOWED_ACTIONS = {"work_priority", "craft", "no_action"}

        async def acomplete(messages: str, **_: object) -> SimpleNamespace:
            self.asked.append(messages)
            return SimpleNamespace(content=answer, usage={"prompt_tokens": 9}, finish_reason="stop")

        self.asked: list[str] = []
        self._role_agents = [Role(), Role()]
        self.agents = [SimpleNamespace(provider=SimpleNamespace(acomplete=acomplete), max_tokens=9, _provider_kwargs={},
                                       _build_messages=lambda system, user: user)]


def lead(monkeypatch: pytest.MonkeyPatch, answer: str, now: dict[str, dict[str, int]]) -> tuple[Crew, SimpleNamespace]:
    monkeypatch.setattr(goals, "gather", lambda state: FACTS)
    monkeypatch.setattr(chief, "_work_now", lambda: now)
    monkeypatch.setattr(quests, "active", list)
    people = [SimpleNamespace(colonist_id="7", name="Bob", skills={"Plants": 8}), SimpleNamespace(colonist_id="8", name="Ana", skills={})]
    return Crew(answer), SimpleNamespace(colony=SimpleNamespace(tick=1), colonists=people)


def a_run(folder: Path) -> None:
    """Two turns: the first was started over once and one of its orders was refused."""
    folder.mkdir(parents=True)
    engine.write_json(folder / "run.json", {"game": "Mine", "save": "Mine (AI)", "model": "m:1"})
    answer = json.dumps({"actions": [{"action_type": "blueprint", "parameters": {"def_name": "Bed"}, "reason": "sleep"}]})
    used = {"prompt_tokens": 1000, "completion_tokens": 200}
    reports = [
        {"ts": 100, "kind": "thinking", "turn": 1, "active": [{"text": "hide", "left": 3}]},
        {"ts": 101, "kind": "colony", "tick": 5000, "date": "1st, 8h", "people": {"7": "Bob"}, "food": 4, "wood": 10},
        {"ts": 110, "kind": "interrupted", "turn": 1}, {"ts": 111, "kind": "thinking", "turn": 1, "active": []},
        {"ts": 131, "kind": "chief", "priorities": ["wood"], "tasks": {"construction_planner": "a bed"}, "work": {}, "usage": used},
        {"ts": 161, "kind": "running", "seconds": 30}, {"ts": 191, "kind": "thinking", "turn": 2, "active": []},
        {"ts": 192, "kind": "colony", "tick": 10000, "people": {"7": "Bob"}, "food": 3, "wood": 60}]
    events = [(150, "deliberation", {"latency_ms": 9000, "summary": "building"}), (150.1, "provider_call", {**used, "raw_output": answer}),
              (160, "action_exec", {"action_type": "blueprint", "parameters": {"def_name": "Bed"}, "target": "7", "success": True}),
              (160, "action_exec", {"action_type": "draft", "parameters": {}, "target": None, "success": False, "error": "no"}),
              (160.5, "score", {"composite": 0.5})]
    (folder / "harness.jsonl").write_text("\n".join(map(json.dumps, reports)) + "\n", encoding="utf-8")
    (folder / "events.jsonl").write_text("\n".join(json.dumps(
        {"timestamp": ts, "tick": 0, "event_type": kind, "agent": "construction_planner", "data": d}) for ts, kind, d in events) + "\n",
        encoding="utf-8")


def _person(i: int, down: bool = False, guest: str = "") -> str:
    """One person as a saved game keeps them, five tabs deep like the things of a map."""
    t = "\t" * 5
    state = f"{t}\t\t<healthState>Down</healthState>\n" if down else ""
    held = f"{t}\t<guest>\n{t}\t\t<guestStatus>Prisoner</guestStatus>{guest}\n{t}\t</guest>\n" if guest else ""
    return (f'{t}<thing Class="Pawn">\n{t}\t<def>Human</def>\n{t}\t<id>Human{i}</id>\n{t}\t<healthTracker>\n{state}'
            f"{t}\t</healthTracker>\n{held}{t}</thing>\n")


def _bed(i: int, x: int, z: int) -> str:
    t = "\t" * 5
    return f'{t}<thing Class="Building_Bed">\n{t}\t<def>Bed</def>\n{t}\t<id>Bed{i}</id>\n{t}\t<pos>({x}, 0, {z})</pos>\n{t}</thing>\n'
