"""The whole thing at once: the real app, engine and RLE process playing against a pretend game and model.

Both crashes that reached a player so far lived between those pieces, where unit tests do not look.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fake_world import World
from textual.widgets import RichLog

from rimharness import HOME, agents, engine, games, goals, guides, history, models, places, sites, supply, wiki
from rimharness.app import HarnessApp

pytestmark = pytest.mark.skipif(not (HOME / "RLE/scripts/run_scenario.py").exists(), reason="RLE is not installed")
OWN = """---
name: night_watch
description: Watches over the colony at night.
actions: move
sees: threats
enabled: yes
---
You are the NIGHT-WATCH of this colony."""


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    data = tmp_path / "data"
    for module, name, value in (
            (engine, "DATA", data), (engine, "CONFIG", data / "config.json"), (engine, "RUNS", tmp_path / "runs"),
            (models, "FILE", data / "models.toml"), (agents, "FOLDER", data / "agents"), (goals, "GOAL", data / "goal.txt"),
            (engine, "PREFS", tmp_path / "Prefs.xml"), (games, "SAVES", tmp_path / "saves"), (games, "INDEX", data / "games.json"),
            (games, "BACKUPS", data / "backups"), (guides, "FOLDER", data / "guides"), (wiki, "FILE", data / "wiki.json"), (engine, "another_run", lambda: False)):
        monkeypatch.setattr(module, name, value)
    games.SAVES.mkdir()
    roles = {"You are the chief of a RimWorld colony": "chief", "NIGHT-WATCH": "night_watch"}
    roles |= {a.instructions.strip()[:80]: a.name for a in agents.load()}
    w = World(games.SAVES, roles)
    monkeypatch.setattr(engine, "GAME", w.url)
    monkeypatch.setenv("FAKE_KEY", "the-right-key")
    monkeypatch.setenv("OPENAI_API_KEY", "a-key-for-someone-else")
    data.mkdir()
    models.FILE.write_text(f"""
[servers.box]
url = "{w.url}/v1"
api_key_env = "FAKE_KEY"
[defaults]
max_tokens = 7000
[models."fake:1".request]
top_p = 0.9
""", encoding="utf-8")
    engine.write_json(engine.CONFIG, {"server": "box", "model": "fake:1", "interval": 1, "game": "Home", "wiki": False})
    yield w
    w.close()


def play(*typed: str, turns: int, each: Callable[[HarnessApp], None] = lambda app: None) -> tuple[HarnessApp, str, list[dict]]:
    """Type into the app, play some turns and return (app, what the screen said, RLE's events)."""
    async def go() -> tuple[HarnessApp, str, list[dict]]:
        app = HarnessApp()
        async with app.run_test(size=(140, 50)) as pilot:
            for s in (*typed, f"/play {turns}"):
                app.query_one("#prompt").value = s
                await pilot.press("enter")
            run = app.run_
            for _ in range(900):
                await pilot.pause(0.1)
                each(app)
                if app.run_ is None and not app.busy:
                    break
            said = "\n".join(line.text for line in app.query_one("#log", RichLog).lines)
            never_ended = app.run_ is not None
            if never_ended:
                app.run_.stop()  # a failed test must not leave an AI running
            assert not never_ended, f"the run never ended:\n{said}"
        return app, said, engine.Tail(run.dir / "events.jsonl").read()

    return asyncio.run(go())


def test_playing_turns_from_start_to_finish(world: World) -> None:
    home = "<gameVersion>1.7.0</gameVersion><playSettings></playSettings>"
    (games.SAVES / "Home.rws").write_text(home, encoding="utf-8")
    (games.SAVES / "Autosave-1.rws").write_text("mine", encoding="utf-8")
    assert agents.save_text(OWN) == []
    engine.PREFS.write_text("<PrefsData><langFolderName>German (Deutsch)</langFolderName></PrefsData>", encoding="utf-8")
    world.routes["/api/v1/ui/alerts?map_id=0"] = [{"label": "Colonist needs rescue", "priority": "High", "explanation": "It hurts (Ana).",
                                                   "targets": [11], "cells": []}]
    app, said, events = play("/goal three beds", "keep the door shut", turns=2)

    # every agent thought in both turns, the player's own included, and none failed
    assert "with error" not in said and "Traceback" not in said, said
    errors = [(e["agent"], e["data"]) for e in events if e["event_type"] == "error"]
    assert not errors and not world.stray
    for a in agents.load():
        assert len(world.prompts(a.name)) == 2, a.name

    # the order reached them, and the quest reached the agent in charge of quests
    assert all("keep the door shut" in p for p in world.prompts("construction_planner"))
    assert "Vagabonds" in world.prompts("quest_runner")[0]

    # the game's alert went to the chief with its meaning, and from there to who answers it
    assert "It hurts (Ana)." in world.prompts("chief")[0] and "turn 2 with it" in world.prompts("chief")[1]
    assert "Carry Ana to a bed" in world.prompts("medical_officer")[0] and "Carry Ana" not in world.prompts("quest_runner")[0]
    assert "! Colonist needs rescue → Medical: Carry Ana to a bed" in said and app.history.turns[1].alerts[0]["turns"] == 2

    # everybody writes in the language of the game
    assert all("in German, whatever language" in p for who in ("chief", "quest_runner") for p in world.prompts(who))

    # the chief led: everyone got its task, it alone set the work, and it heard from the agents
    told, idle = world.prompts("construction_planner")[0], world.prompts("social_overseer")[0]
    assert "YOUR TASK: Put three beds inside" in told and "nothing this turn" in idle and "Put three beds inside" in idle
    assert "best Plants" not in told and "VALID WORK TYPES" not in told and "to_chief" in told
    assert "Valid action_type values for this role: blueprint" in told and "work_priority" not in told.split("Valid action_type")[1]
    assert "resource_manager needs hands" in world.prompts("chief")[1] and "WORK NOW" in world.prompts("chief")[0]
    assert "→ Construction: Put three beds inside" in said and "PlantCutting 1" in said

    assert "Plant_Corn" in world.prompts("chief")[0]  # what a field grows comes from another question to the game

    # times and tokens: the screen, the files read again later and what the model said it spent all agree
    again = history.load(next(engine.RUNS.iterdir()))
    calls = sum(who not in ("", "warm_up") for who, _, _ in world.asked)
    assert [t.number for t in again.turns] == [1, 2] and sum(t.read for t in again.turns) == 10 * calls
    assert [(t.read, t.wrote, len(t.orders)) for t in again.turns] == [(t.read, t.wrote, len(t.orders)) for t in app.history.turns]
    first = again.turns[0]
    assert first.thought > 0 and first.ran >= 1 and again.hours(1) == 1 and len(first.colony["people"]) == 3
    assert again.about == {"game": "Home", "save": "Home (AI)", "model": "fake:1"}
    assert said.count("⏱ Thought") == 2 and "1.0 hours in the colony" in said

    # their orders reached the game
    sent = [x["def_name"] for b in world.blueprints for x in b["blueprint"]["buildings"]]
    assert sent.count("Bed") == 3 and any("PlantCutting" in json.dumps(b) for _, b in world.posts)

    # a stockpile in one corner of the farm: every order still reaches the game, which is the one to judge
    assert len(world.farms) == 2 and "already" not in said.replace("floor already", "")

    # two big lots side by side share a wall, each keeps its door, and the second turn knows they are on the way
    rooms = [b["blueprint"]["buildings"] for b in world.blueprints if len(b["blueprint"]["buildings"]) > 1]
    assert [len(r) for r in rooms] == [40, 31] and [sum(x["def_name"] == "Door" for x in r) for r in rooms] == [1, 1]
    builder = world.prompts("construction_planner")
    assert "FREE LOTS" in builder[0] and "- A1: big, inside" in builder[0] and "DRAWING" in builder[0]
    assert "- A1: big" not in builder[1] and "walls or doors still to build: 40" in builder[1]
    assert any(len(b["blueprint"]["floors"]) == 77 for b in world.blueprints) and "lay floor in A1" in said
    assert "MATERIALS for everything" in builder[1] and "WoodLog: 0 of 626 -> 626 TO GET. resource_manager" in builder[1]
    assert "GET THESE MATERIALS" not in world.prompts("resource_manager")[0]
    assert "WoodLog: 0 of 626, 626 to go. designate_area Harvest at x1=" in world.prompts("resource_manager")[1]
    assert "WoodLog for what is ordered: 0 of 626 → Resources" in said and again.turns[1].needs[0]["need"] == 626
    assert "Bed does not fit" in builder[1] or "Bed does not fit" in said  # the same beds again, on top of the others
    assert "DRAWING" not in world.prompts("resource_manager")[0] and "BASE PLAN, reviewed" not in world.prompts("social_overseer")[0]

    # crafting: ordered on the first turn, updated instead of repeated on the second; what can't be made says why
    assert [(b["recipe_def_name"], b["target_count"]) for b in world.bills] == [("CookMealSimple", 10)], said
    assert sum("bill/update" in path for path, _ in world.posts) == 1
    assert "craft MealSimple, keep 10" in said and "Build one of: CraftingSpot" in " ".join(said.split())
    cook = world.prompts("resource_manager")
    assert "NONE, it stands idle" in cook[0] and "CookMealSimple keep 10" in cook[1]

    # they know what they really have: near and not forbidden, stored or not
    assert "ComponentIndustrial: 30, reserve 6" in cook[0] and "Steel: 9, reserve 120 -> LOW" in cook[0]
    assert "WORKBENCHES" not in world.prompts("construction_planner")[0] and "STOCK near" in world.prompts("construction_planner")[0]

    # the sites they got are free ones worked out this turn, and they know where the wood is
    for p in world.prompts("resource_manager"):
        assert "FARM SITE (free fertile soil" in p and "TREES (the source of WoodLog)" in p and "(verified" not in p

    # the model claimed the goal was met from the start; the game only agreed once the beds stood
    assert "0 of 3 Bed" in said and "GOAL MET" in said and goals.read_goal() == ""

    # the model's settings and key travelled, and no other key did
    for who, body, auth in world.asked:
        assert auth == "Bearer the-right-key"
        assert who == "warm_up" or (body["max_tokens"], body["top_p"]) == (7000, 0.9)

    # the player's saves are intact and the AI kept its own
    names = {p.stem for p in games.SAVES.glob("*.rws")}
    assert {"Home", "Home (AI)", "Home (AI) t1"} <= names
    assert (games.SAVES / "Home.rws").read_text(encoding="utf-8") == home

    # it was loaded through a passing copy that turns manual work priorities on
    assert [b["file_name"] for path, b in world.posts if path == "/api/v1/game/load"] == [f"Home {games.LOADING}"]
    assert not [n for n in names if games.LOADING in n]
    assert app.cfg["game"] == "Home (AI)"
    assert [p.read_text(encoding="utf-8") for p in games.BACKUPS.glob("*.rws")] == ["mine"]
    assert not [b for path, b in world.posts if "game/save" in path and b["file_name"] == "Home"]


def test_a_silent_model_holds_the_game_until_it_answers(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The computer slept, the connection died, and the colony ran five turns with nobody thinking."""
    (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    awake: list[bool] = []
    monkeypatch.setattr(engine, "keep_awake", awake.append)
    world.silence = 2 * (len(agents.load()) + 1)  # two whole attempts: the team and the chief
    app, said, _ = play("/goal three beds", turns=2)
    assert said.count("The model is not answering") >= 1 and "with error" not in said, said
    assert world.silence == 0 and world.ran_silent == 0
    assert app.turn == 2 and len(world.prompts("construction_planner")) == 2
    assert awake[0] is True and awake[-1] is False


def test_a_turn_most_agents_failed_is_not_played(world: World) -> None:
    (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    team = [a.name for a in agents.load()]
    world.mute = set(team[2:])
    stops: list[int] = []

    def player(app: HarnessApp) -> None:
        if app.state.startswith("stopped by a failure") and app.paused:
            stops.append(len(world.prompts(team[1])))  # team[0] is the map agent: the map is the same, it is not asked again
            world.mute = {team[-1]}  # one agent failing is no reason to stop
            app.action_pause()

    app, said, _ = play(turns=1, each=player)
    assert stops == [2], said  # tried again once by itself, then left it to the player
    assert f"Only 3 of {len(team) + 1} agents answered" in said  # the chief is one of them
    assert "■ Stopped" in said and "with error" not in said
    assert world.ran_silent == 0 and app.turn == 1 and len(world.prompts(team[1])) == 3 and len(world.prompts(team[0])) == 1


def test_without_a_chief_the_team_plays_on_its_own(world: World) -> None:
    (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    world.mute = {"chief"}
    _, said, _ = play(turns=1)
    assert "each agent decides on its own this turn" in said and "with error" not in said, said
    told = world.prompts("resource_manager")[0]
    assert "VALID WORK TYPES" in told and "COLONY CHIEF decided" not in told
    assert any("PlantCutting" in json.dumps(b) for _, b in world.posts)  # resource_manager's own order


def test_a_team_changed_before_the_run_plays(world: World) -> None:
    """Agents off, edited and added at once: the team is rebuilt on the first turn."""
    team = {a.name: a for a in agents.load()}
    agents.toggle(team["social_overseer"])
    agents.toggle(team["map_analyst"])
    medic = agents.render(team["medical_officer"]).replace("\n---\n", "\n---\nCHANGED MEDIC. ", 1)
    world.roles = {"CHANGED MEDIC": "new_medic", **world.roles}
    assert agents.save_text(medic, "medical_officer") == [] and agents.save_text(OWN) == []
    (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    _, said, events = play(turns=1)
    assert not [e for e in events if e["event_type"] == "error"], said
    assert len(world.prompts("new_medic")) == len(world.prompts("night_watch")) == 1
    assert not world.prompts("social_overseer") and not world.prompts("map_analyst")


@pytest.mark.parametrize(("break_it", "expected"), [
    (lambda w, m: None, "There is no saved game named 'Home'"),
    (lambda w, m: m.delenv("FAKE_KEY"), "environment variable FAKE_KEY"),
    (lambda w, m: m.setattr(engine, "GAME", "http://127.0.0.1:9"), "RimWorld is not open"),
])
def test_what_is_missing_is_explained(world: World, monkeypatch: pytest.MonkeyPatch, break_it, expected: str) -> None:
    if "saved game" not in expected:
        (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    monkeypatch.setattr(games, "mod_installed", lambda: True)
    monkeypatch.setattr(games, "active_mods", lambda: {games.MOD})
    monkeypatch.setattr(games, "running", lambda: False)
    break_it(world, monkeypatch)

    async def go() -> str:
        app = HarnessApp()
        async with app.run_test(size=(200, 50)) as pilot:
            app.query_one("#prompt").value = "/play"
            await pilot.press("enter")
            for _ in range(200):
                await pilot.pause(0.1)
                if app.run_ is None:
                    break
            return " ".join(line.text.strip() for line in app.query_one("#log", RichLog).lines)

    assert expected in asyncio.run(go())


def test_the_test_colony_is_kept_every_turn(world: World) -> None:
    """With no game chosen nothing was saved, and closing the app lost the colony."""
    (games.SAVES / f"{games.TEST}.rws").write_text("new", encoding="utf-8")
    engine.write_json(engine.CONFIG, {**engine.load_config(), "game": ""})
    after_a_turn: list[set[str]] = []

    def watch(app: HarnessApp) -> None:
        if app.run_ and app.turn == 2 and not after_a_turn:  # still playing
            after_a_turn.append({p.stem for p in games.SAVES.glob("*.rws")})

    app, said, _ = play(turns=2, each=watch)
    assert {"Test colony (AI)", "Test colony (AI) t1"} <= after_a_turn[0], said
    assert app.cfg["game"] == "Test colony (AI)"  # the next run carries on from there
    assert (games.SAVES / f"{games.TEST}.rws").read_text(encoding="utf-8") == "new"


def test_stopping_during_a_snapshot_still_saves_the_game(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[str] = []

    def slow(name: str, wait: bool = True) -> None:
        time.sleep(0.5)
        saved.append(name)
        (games.SAVES / f"{name}.rws").write_text("x", encoding="utf-8")

    monkeypatch.setattr(games, "save", slow)

    async def go() -> str:
        app = HarnessApp()
        async with app.run_test() as pilot:
            app.run_, app.turn = engine.Run(app.cfg), 4
            app.loaded = games.Loaded("Home", "Home (AI)", 3, 0)
            app.save_turn()
            app.end_run()
            for _ in range(50):
                await pilot.pause(0.1)
                if len(saved) > 1 and not app.busy:
                    break
            return app.cfg["game"]

    assert asyncio.run(go()) == "Home (AI)" and saved == ["Home (AI)", "Home (AI)"]
    assert (games.SAVES / "Home (AI) t4.rws").exists()


def test_nothing_the_agents_need_is_left_out_of_the_run_folder(world: World) -> None:
    """The scenario RLE gets never names a save: it must play the game the app loaded, not load another."""
    run = engine.Run({**engine.load_config(), "turns": 1})
    started: list[list[str]] = []

    class Fake:
        def __init__(self, args: list[str], **kw: object) -> None:
            started.append([*args, json.dumps(dict(kw["env"]), default=str)])  # type: ignore[call-overload]

    with pytest.MonkeyPatch.context() as m:
        m.setattr(engine.subprocess, "Popen", Fake)
        run.start(2, 3, 5)
    run._log.close()
    scenario = json.loads((run.dir / "scenario.yaml").read_text(encoding="utf-8"))
    assert "save_name" not in scenario and "a-key-for-someone-else" not in started[0][-1]


def test_quiet_turns_ask_only_the_chief_and_an_alarm_ends_them(world: World) -> None:
    (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    engine.write_json(engine.CONFIG, {**engine.load_config(), "interval": 2})  # a quiet turn runs twice as long: 4 s
    world.quiet = True

    def player(app: HarnessApp) -> None:
        if app.turn == 2 and app.state.startswith("running") and len(world.prompts("chief")) == 2:
            world.routes["/api/v1/ui/alerts?map_id=0"] = [{"label": "Raid", "priority": "Critical"}]
            world.quiet = False

    began = time.monotonic()
    app, said, _ = play(turns=3, each=player)
    assert "with error" not in said and "not answering" not in said and not world.stray, said
    # turn 1: the analyst looks at the map next to the chief. Turn 2: the chief alone. Turn 3: everybody, but the map
    # is the same and the analyst's reading of turn 1 is used again
    assert [len(world.prompts(w)) for w in ("chief", "map_analyst", "construction_planner")] == [4, 1, 1]  # 1 to name who answers
    assert "· The map has not changed: the map reading of the last turn is used again" in said
    assert [t.quiet for t in app.history.turns] == [True, True, False]
    assert said.count("☾ Quiet turn") == 2  # the chief was asked who answers the raid, and said nobody alone
    assert re.search(r"⚠ Raid\n.*Raid: it concerns everybody, the turn ends\. it concerns everybody\n  It concerns the whole "
                     r"colony: the next turn starts now", said)
    assert app.history.turns[0].ran >= 4 > app.history.turns[1].ran and time.monotonic() - began < 120
    assert [len(t.orders) for t in app.history.turns][:2] == [0, 0]


def test_the_chief_names_who_answers_an_alert_nobody_had(world: World) -> None:
    (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    engine.write_json(engine.CONFIG, {**engine.load_config(), "interval": 8})
    world.designated = {"agent": "medical_officer", "doing": "carry Bob to a bed"}

    def game(app: HarnessApp) -> None:
        if app.turn == 1 and app.state.startswith("running") and not world.routes.get("/api/v1/ui/alerts?map_id=0"):
            world.routes["/api/v1/ui/alerts?map_id=0"] = [{"label": "Colonist needs rescue", "priority": "Critical",
                                                          "explanation": "Carry them to a bed.", "target_ids": []}]

    app, said, _ = play(turns=2, each=game)
    assert "with error" not in said and not world.stray, said
    assert "Colonist needs rescue: Medical answers it. carry Bob to a bed" in said, said
    assert "The game waits while Medical answers it; then the turn goes on" in said
    assert app.history.turns[0].ran >= 8  # the turn kept its time
    named = [p for p in world.prompts("chief") if "no agent is in charge of" in p]
    assert len(named) == 1 and "Colonist needs rescue: Carry them to a bed." in named[0] and "- medical_officer: " in named[0]
    during = world.prompts("medical_officer")[1]
    assert "ALERTS YOU ANSWER this turn" in during and "The chief says: carry Bob to a bed" in during
    assert [len(world.prompts(w)) for w in ("research_director", "construction_planner")] == [2, 2]  # nobody else between


def test_a_mad_animal_is_answered_by_defense_alone_and_the_turn_goes_on(world: World) -> None:
    (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    engine.write_json(engine.CONFIG, {**engine.load_config(), "interval": 8})
    squirrel = {"id": 900, "name": "Unknown", "health": 1.0, "position": {"x": 44, "y": 0, "z": 40}}
    world.orders["defense_commander"] = [{"action_type": "attack", "target_colonist_id": "11", "priority": 10,
                                          "reason": "it bites", "parameters": {"target": 900}}]
    world.routes["/api/v1/map/pawns?map_id=0"] = world.routes["/api/v1/colonists"]
    world.routes["/api/v1/colonists/detailed"] = [
        {"colonist": c, "colonist_work_info": {"skills": [{"name": "Melee", "level": 6}], "current_job": "Sow"},
         "colonist_medical_info": {"hediffs": []}} for c in world.routes["/api/v1/colonists"]]

    def game(app: HarnessApp) -> None:
        if app.turn == 1 and app.state.startswith("running") and not world.events:
            world.routes["/api/v1/map/pawns?map_id=0"] = [*world.routes["/api/v1/colonists"], squirrel]
            world.creatures[(44, 40)] = {"thing_id": 900, "def_name": "Squirrel", "label": "squirrel", "categories": ["Animals"]}
            world.events.append(("letter_received", {"letter": {"label": "Mad animal", "def": "ThreatSmall"}, "targets": {
                "primaryLabel": "Squirrel", "primaryDefName": "Squirrel", "primaryPos": "(43, 0, 40)"}}))

    app, said, events = play(turns=2, each=game)
    assert "⚠ Mad animal (Squirrel) at x=43,z=40\n  The game waits while Defense answers it; then the turn goes on" in said, said
    assert "with error" not in said and not world.stray
    assert app.history.turns[0].ran >= 8  # the turn kept its time
    before, during, after = world.prompts("defense_commander")  # the first turn, the alarm, the second turn
    assert "DANGER NOW. " not in before and "no_action" in before
    assert "THE GAME WAS PAUSED IN THE MIDDLE OF THE TURN: Mad animal (Squirrel) at x=43,z=40. Only you were called" in during
    assert "squirrel (target 900) at x=44,z=40" in during and "Melee 6" in during
    assert "MIDDLE OF THE TURN" not in after and [len(world.prompts(w)) for w in ("chief", "research_director")] == [2, 2]
    assert "DANGER NOW. " in world.prompts("chief")[1] and "DANGER NOW. " not in world.prompts("research_director")[1]
    jobs = [b for path, b in world.posts if path == "/api/v1/pawn/job"]
    assert {"pawn_id": 11, "job_def": "AttackMelee", "queue": False, "target_thing_id": 900} in jobs
    done = [e["data"] for e in events if e["event_type"] == "action_exec" and e["tick"] == 0 and e["data"]["action_type"] == "attack"]
    assert any("attack needs a target" in str(r.get("error")) for r in done)  # nobody to fight at the start of the turn
    assert any(r["success"] for r in done)  # and the answer to the alarm, in the same turn


def test_orders_without_a_colonist_reach_the_game_or_say_why_not(world: World) -> None:
    (games.SAVES / "Home.rws").write_text("x", encoding="utf-8")
    world.routes["/api/v1/dev/endpoints"] = {"endpoints": [{"path": supply.PLANNED}, {"path": supply.CANCEL}, {"path": sites.REMOVE}, {"path": places.REINSTALL}]}
    world.routes["/api/v1/map/zones"] = {"zones": [{"id": 4, "type": "Zone_Stockpile", "label": "Supply", "cells_count": 25}]}
    world.routes[supply.PLANNED] = [{"id": 5, "builds": "TableStonecutter", "stage": "blueprint", "position": {"x": 30, "z": 30},
                                     "materials_needed": []}]
    world.orders["construction_planner"] = [{"action_type": "cancel_plan", "target_colonist_id": None, "priority": 8,
                                             "reason": "one is enough", "parameters": {"ids": [5]}},
                                            {"action_type": "move_building", "target_colonist_id": None, "priority": 6,
                                             "reason": "out of the rain", "parameters": {"building": 31, "x": 5, "z": 6}}]
    world.orders["resource_manager"] = [{"action_type": "tame", "target_colonist_id": None, "priority": 8,
                                         "reason": "a pack animal", "parameters": {"target": 900}},
                                        {"action_type": "remove_zone", "target_colonist_id": None, "priority": 7,
                                         "reason": "one stockpile is enough", "parameters": {"zone": 4}}]
    world.built.append({"id": 31, "def": "SimpleResearchBench", "position": {"x": 3, "z": 3}})
    app, said, events = play(turns=1)
    assert ("/api/v1/map/blueprints/cancel", {"map_id": 0, "ids": [5]}) in world.posts
    assert ("/api/v1/map/zone/remove", {"map_id": 0, "zone_id": 4}) in world.posts
    done = {e["data"]["action_type"]: e["data"] for e in events if e["event_type"] == "action_exec"}
    assert ("/api/v1/map/building/reinstall", {"map_id": 0, "building_id": 31, "rotation": 0, "position": {"x": 5, "y": 0, "z": 6}}) in world.posts
    assert done["cancel_plan"]["success"]
    assert not done["tame"]["success"] and "target_colonist_id" in done["tame"]["error"]  # never skipped as if done
