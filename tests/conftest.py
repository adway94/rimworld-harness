"""Fixtures shared by the offline tests: no game, no model server."""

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
    agents, alerts, chief, control, engine, games, goals, guides, help, history, knowledge, layout, ledger, memory, models, prompts, quests,
    requests, screens, stock, supply, taming, watch, wiki,
)
from rimharness.app import MODES, HarnessApp, Picker, model_rows
from helpers import Ground, _bed, _person


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("RIMHARNESS_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(goals, "GOAL", tmp_path / "goal.txt")
    monkeypatch.setattr(agents, "FOLDER", tmp_path / "agents")
    monkeypatch.setattr(layout, "FILE", tmp_path / "layout.json")
    monkeypatch.setattr(ledger, "FOLDER", tmp_path / "ledger")
    monkeypatch.setattr(requests, "FOLDER", tmp_path / "requests")
    monkeypatch.setattr(games, "SAVES", tmp_path / "saves")
    monkeypatch.setattr(games, "INDEX", tmp_path / "games.json")
    monkeypatch.setattr(games, "BACKUPS", tmp_path / "backups")
    memory.forget()  # every module starts from nothing known, as in a new run
    monkeypatch.setattr(engine, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(models, "FILE", tmp_path / "models.toml")
    monkeypatch.setattr(engine, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(engine, "PREFS", tmp_path / "Prefs.xml")
    monkeypatch.delenv("RIMHARNESS_LANGUAGE", raising=False)
    monkeypatch.setattr(engine, "GAME", "http://127.0.0.1:9")
    monkeypatch.setattr(engine, "_routes", {"-"})  # an older mod, unless a test says otherwise
    monkeypatch.setattr(control, "_push", 0)
    monkeypatch.setattr(control, "_hurry", False)
    monkeypatch.setattr(guides, "FOLDER", tmp_path / "guides")
    monkeypatch.setattr(wiki, "FILE", tmp_path / "wiki.json")
    return tmp_path


@pytest.fixture
def watched(monkeypatch: pytest.MonkeyPatch) -> dict:
    """What the game answers to the watch, starting from nothing known."""
    answers: dict = {"posts": []}

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if method == "POST":
            answers["posts"].append((path.rsplit("/", 1)[1], body))
            return None
        if path.endswith("things-at"):
            return [t for t in answers["beasts"] if (t["position"]["x"], t["position"]["z"]) == (body["position"]["x"], body["position"]["z"])]
        return answers[next(k for k in ("detailed", "colonists", "alerts", "inventory", "pawns", "things") if k in path)]

    monkeypatch.setattr(engine, "game", game)
    return answers


@pytest.fixture
def zoo(watched: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A colony with Bob, good with animals, and Vivo, who is not; an alpaca, a hare and a tamed donkey."""
    monkeypatch.setattr(knowledge, "facts", lambda defs: {
        "Alpaca": ["Alpaca [Creature]; wildness 25.0%; gives WoolAlpaca every 10 days; needs a pen; value 350"],
        "Hare": ["Hare [Creature]; wildness 75.0%; value 50"]}[defs[0]])
    world = {"tick": 100_000, "job": "Sow", "faction": None, "refuse": False, "posts": [], "incidents": [],
             "at": {1: (10, 10), 2: (12, 10), 50: (40, 10), 60: (20, 10), 70: (30, 30)}}
    watch._people[:] = [{"id": 1, "name": "Bob", "at": (10, 10), "skills": {"animals": 6}},
                        {"id": 2, "name": "Vivo", "at": (12, 10), "skills": {"animals": 1}}]

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        place = lambda i: {"x": world["at"][i][0], "y": 0, "z": world["at"][i][1]}  # noqa: E731
        if method == "POST":
            if "interactions" in path and world["refuse"]:
                raise httpx.HTTPStatusError("busy", request=httpx.Request("POST", "http://x"), response=httpx.Response(400))
            world["posts"].append(body)
            if "job_def" in body:
                world["job"] = body["job_def"]
            return None
        if path.endswith("state"):
            return {"game_tick": world["tick"]}
        if "incidents" in path:
            return {"incidents": world["incidents"]}
        if "animals" in path:
            beasts = {50: ("Alpaca", world["faction"]), 60: ("Hare", None), 70: ("Donkey", "PlayerColony")}
            return [{"id": i, "def": d, "position": {"x": world["at"][i][0], "y": world["at"][i][1], "z": 0}, **({"faction": f} if f else {})}
                    for i, (d, f) in beasts.items() if i in world["at"]]
        if "detailed?id=" in path:
            return {"colonist_work_info": {"current_job": world["job"]}}
        everyone = [{"id": i, "name": {1: "Bob", 2: "Vivo", 80: "Fizz"}.get(i, "Unknown"), "position": place(i)} for i in world["at"]]
        return [p for p in everyone if p["id"] < 10] if "colonists" in path else everyone

    monkeypatch.setattr(engine, "game", game)
    return world


@pytest.fixture
def jail(watched: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A base whose lot A1 is a closed room with two beds, Vivo and Bob, and the saved game as text."""
    from rimharness import prison

    world = Ground(monkeypatch)
    layout._look((60, 60))
    world.order(lot="A1")
    world.build()
    room = {n: r for n, r, _ in layout._lots()}["A1"]
    bed = (room[0] + 2, room[1] + 2)
    world.stands += [("Bed", *bed), ("Bed", bed[0], bed[1] + 1), ("Bed", bed[0] + 2, bed[1]), ("Bed", bed[0] + 2, bed[1] + 1)]
    layout._look((60, 60))
    watch._people[:] = [{"id": 1, "name": "Vivo", "at": (10, 10), "skills": {"social": 9}},
                        {"id": 2, "name": "Bob", "at": (12, 10), "skills": {"social": 3}}]
    loyal = "<interactionMode>MaintainOnly</interactionMode><resistance>9.5</resistance><recruitable>False</recruitable>"
    state = {"save": _bed(7, *bed) + _person(1) + _person(2) + _person(40, down=True) + _person(41) + _person(50, guest=loyal),
             "loads": [], "posts": [], "at": {1: (10, 10), 2: (12, 10), 40: (30, 10), 41: (31, 10), 50: (33, 10), 60: (5, 5)}}
    monkeypatch.setattr(games, "peek", lambda: state["save"])
    monkeypatch.setattr(games, "reload", lambda text: (state["loads"].append(text), state.update(save=text)))
    plain = engine.game

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if method == "POST" and "pawn/" in path:
            state["posts"].append((path.rsplit("/", 1)[1], body))
            return None
        place = lambda i: {"x": state["at"][i][0], "y": 0, "z": state["at"][i][1]}  # noqa: E731
        if "map/animals" in path:
            return [{"id": 60, "def": "Hare", "position": place(60)}]
        if "map/pawns" in path or path.endswith("/colonists"):
            names = {1: "Vivo", 2: "Bob", 40: "Kopp", 41: "Yang", 50: "Roach", 60: "Hare"}
            return [{"id": i, "name": names[i], "position": place(i)} for i in state["at"] if not path.endswith("/colonists") or i < 10]
        return plain(method, path, timeout, body)

    monkeypatch.setattr(engine, "game", game)
    state["cells"] = next(r["cells"] for r in layout._seen["rooms"] if r["name"] == "A1")
    return state
