"""Offline tests of games, saves, runs and agents on disk."""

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
from typing import Any

import httpx
import pytest
from rich.text import Text
from textual.widgets import RichLog, Static

from rimharness import (
    agents, alerts, chief, control, engine, games, goals, guides, help, history, knowledge, layout, letters, memory, models, prompts,
    quests, screens, stock, supply, taming, watch, wiki,
)
from rimharness.app import MODES, HarnessApp, Picker, model_rows
from helpers import a_run, kinds


def test_agents_create_edit_toggle_and_restore() -> None:
    text = "---\nname: zoo\ndescription: d\nactions: work_priority\nsees: zones\nenabled: yes\n---\nFeed them."
    a, problems = agents.parse(text)
    assert not problems and agents.parse(agents.render(a))[0] == a
    agents.save(a)
    assert agents.load()[-1].name == "zoo" and len(agents.load()) == 9  # 7 built-ins + quest_runner + zoo
    assert agents.parse(text.replace("work_priority", "fly"))[1]
    medic = agents.load()[6]
    agents.toggle(medic)
    assert not agents.load()[6].enabled
    agents.toggle(agents.load()[6])
    assert agents.load()[6] == medic


def test_games_never_write_over_yours_and_explain_errors(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    games.SAVES.mkdir()
    (games.SAVES / "Mine.rws").write_text("<gameVersion>1.7.1 rev1</gameVersion>", encoding="utf-8")
    assert games._copy_name("Mine") == "Mine (AI)" and games.check_name("mine") and games.check_name("a/b")
    with pytest.raises(engine.Problem, match="Did you mean 'Mine'"):
        games.find("Mne")
    monkeypatch.setattr(games, "mod_installed", lambda: False)
    assert "not installed" in games.diagnose()
    monkeypatch.setattr(games, "mod_installed", lambda: True)
    monkeypatch.setattr(games, "active_mods", lambda: {"ludeon.rimworld"})
    assert "not enabled" in games.diagnose()
    monkeypatch.setattr(games, "active_mods", lambda: {games.MOD})
    monkeypatch.setattr(games, "running", lambda: False)
    with pytest.raises(engine.Problem, match="not open"):
        games.ensure_ready()


def test_a_new_colony_waits_while_the_game_is_busy_landing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    asked: list[str] = []

    def game(method: str, path: str, *args: object) -> None:
        asked.append(path)
        if "speed" in path and asked.count(path) < 3:  # what the real game answered right after the map appeared
            raise httpx.HTTPStatusError("busy", request=httpx.Request(method, path), response=httpx.Response(409))
    monkeypatch.setattr(engine, "game", game)
    monkeypatch.setattr(games.time, "sleep", lambda s: None)
    games._run_a_moment(threading.Event())
    assert asked.count("/api/v1/game/speed?speed=3") == 3


def test_turn_snapshots_keep_only_the_newest(sandbox: Path) -> None:
    games.SAVES.mkdir()
    for turn in range(1, 6):
        p = games.SAVES / f"Mine (AI) t{turn}.rws"
        p.write_text("x", encoding="utf-8")
        os.utime(p, (1000 + turn, 1000 + turn))
    (games.SAVES / "Mine (AI).rws").write_text("x", encoding="utf-8")
    i = games._index()
    i["ours"] = ["Mine (AI)"] + [f"Mine (AI) t{t}" for t in range(1, 6)]
    engine.write_json(games.INDEX, i)
    assert games.trim_turn_saves("Mine (AI)", 3) == 2
    assert sorted(p.stem for p in games.SAVES.glob("*.rws")) == [
        "Mine (AI)", "Mine (AI) t3", "Mine (AI) t4", "Mine (AI) t5"]
    assert json.loads(games.INDEX.read_text(encoding="utf-8"))["ours"] == [
        "Mine (AI)", "Mine (AI) t3", "Mine (AI) t4", "Mine (AI) t5"]


def test_refresh_rebuilds_the_team_with_the_helix_the_sdk_stores(sandbox: Path) -> None:
    """The SDK keeps the helix as _helix; no agent ever carries a plain helix, and reading
    model.helix crashed the first turn the team changed."""
    from rle.harness.felix.provider_factory import build_helix

    helix, provider = build_helix("default"), SimpleNamespace(provider_name="test")
    analyst = SimpleNamespace(ROLE_NAME="map_analyst", provider=provider, _helix=helix,
                              _provider_kwargs={}, _no_think=False)
    spokes = SimpleNamespace(remove_spoke=lambda name: None,
                             create_spoke=lambda name, agent=None: agent)
    harness = SimpleNamespace(_agents=[analyst], _map_analyst=analyst, _role_agents=[],
                              spoke_manager=spokes)
    agents.refresh(harness)
    built = {a.ROLE_NAME: a for a in harness._agents}
    assert set(built) == {a.name for a in agents.load() if a.enabled}
    quest = built["quest_runner"]
    assert quest._helix is helix and quest.provider is provider and quest._spoke is quest
    assert harness._map_analyst is analyst
    assert harness._role_agents == [a for a in harness._agents if a.ROLE_NAME != "map_analyst"]


def test_save_as_keeps_the_open_game(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The test colony is not kept: /save turns it into a game to carry on with."""
    games.SAVES.mkdir()
    monkeypatch.setattr(games, "ensure_ready", lambda: "1.7")
    monkeypatch.setattr(engine, "game", lambda *a, **k: None)

    async def go() -> None:
        app = HarnessApp()
        async with app.run_test() as pilot:
            app.run_, app.loaded = engine.Run(app.cfg), games.Loaded(games.TEST_TITLE, "", 3, 0)
            app.command("/save", "a/b")
            assert not app.busy
            app.command("/save", "Keeper")
            for _ in range(50):
                await pilot.pause(0.05)
                if not app.busy:
                    break
            assert app.cfg["game"] == app.loaded.save_to == "Keeper" and "Keeper" in games._index()["ours"]
            app.run_ = None

    asyncio.run(go())


@pytest.mark.parametrize(("text", "expected"), [
    ("<playSettings>\n<a/>", "<playSettings><useWorkPriorities>True</useWorkPriorities>\n<a/>"),
    ("<playSettings><useWorkPriorities>False</useWorkPriorities>", "<playSettings><useWorkPriorities>True</useWorkPriorities>"),
    ("<playSettings><useWorkPriorities>True</useWorkPriorities>", None),
])
def test_manual_priorities_are_on_without_touching_the_save(sandbox: Path, text: str, expected: str | None) -> None:
    games.SAVES.mkdir()
    (games.SAVES / "Mine.rws").write_bytes(text.encode())
    with games._prepared("Mine", "Mine") as name:
        assert (name != "Mine") == bool(expected)
        assert (games.SAVES / f"{name}.rws").read_bytes().decode() == (expected or text)
    assert [(p.name, p.read_bytes().decode()) for p in games.SAVES.iterdir()] == [("Mine.rws", text)]


def test_a_save_that_looks_different_is_left_alone_and_said(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    games.SAVES.mkdir()
    (games.SAVES / "Odd.rws").write_bytes(b"<savegame><meta/><game/></savegame>")
    games.oddities()  # what other tests left
    with games._prepared("Odd", "Odd") as name:
        assert name == "Odd"  # nothing it knows how to change: loaded as it is
    told = games.oddities()
    assert told == ["turn manual work priorities on", "give the colony a name, so from the fourth day on the game may stop to ask for one"]
    assert games.oddities() == []
    posted: list[str] = []
    monkeypatch.setattr(games, "_post", lambda path, *a: posted.append(path))
    assert games.reload("<savegame><game><thing></game></savegame>") is False and not posted  # it would have been damaged
    assert "change the saved game" in games.oddities()[0] and not list(games.SAVES.glob(f"*{games.LOADING}*"))
    assert kinds(sandbox).count("save_format") == 3


def test_a_colony_without_a_name_gets_one_and_the_clock_does_not_stop() -> None:
    save = (b'<li><def>PlayerColony</def>\n\t<loadID>11</loadID></li><li Class="Settlement"><faction>Faction_0</faction>'
            b'<nameInt>Palmston</nameInt></li><li Class="Settlement"><faction>Faction_11</faction><nameInt>Colony</nameInt></li>')
    named = games._named(save, "Fish & chips (AI)")
    assert b"<def>PlayerColony</def>\n\t<name>Fish &amp; chips</name>\n\t<loadID>11</loadID>" in named
    assert named.count(b"<namedByPlayer>True</namedByPlayer>") == 1 and b"Colony</nameInt><namedByPlayer>" in named
    assert games._named(named, "Other") == named  # the player's own name stays


def test_a_run_is_read_back_turn_by_turn(sandbox: Path) -> None:
    a_run(engine.RUNS / "20260101-100000")
    (engine.RUNS / "20260101-110000").mkdir()  # nothing was played
    (_, h), = history.runs()
    t = h.turns[0]
    assert (t.thought, t.ran, t.interrupted, h.hours(1), t.read, t.wrote, t.accepted) == (60.5, 30, 1, 2, 2000, 400, 1)
    assert t.agents["colony_chief"].seconds == 20 and t.slowest() == "colony_chief"
    page = screens.turn_page(h, 1, agents.look(agents.load()), True).plain
    for x in ("Thought 1:00, started over 1x", "2.0 hours in the colony", "read 2.0K, wrote 400", "wood 10 → 60", "✔ build Bed → Bob",
              "✖ draft: no", "→ a bed", "⎿ build Bed: sleep", "G plays on"):
        assert x in page, x
    assert (history.clock(59.6), history.clock(3661), history.amount(999), history.amount(1_250_000)) == ("1:00", "1:01:01", "999", "1.25M")


def test_turns_opens_an_old_run_and_plays_on_from_a_turn(sandbox: Path) -> None:
    a_run(engine.RUNS / "20260101-100000")
    games.SAVES.mkdir()
    (games.SAVES / "Mine (AI) t1.rws").write_text("x", encoding="utf-8")

    async def go() -> str:
        app = HarnessApp()
        async with app.run_test(size=(140, 50)) as pilot:
            app.command("/turns", "")
            for key in ("enter", "enter"):  # the run, then its last turn
                await pilot.pause()
                await pilot.press(key)
            await pilot.pause()
            assert isinstance(app.screen, screens.TurnView) and app.screen.number == 2
            await pilot.press("g")  # this turn has no save
            assert isinstance(app.screen, screens.TurnView)
            await pilot.press("left", "g")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            return app.cfg["game"]

    assert asyncio.run(go()) == "Mine (AI) t1"


def test_what_a_module_remembers_is_registered_so_a_new_run_starts_clean() -> None:
    loose = []
    for f in (Path(__file__).parent.parent / "src" / "rimharness").glob("*.py"):
        if f.name in ("app.py", "screens.py", "help.py", "engine.py", "memory.py"):  # the screen and process handles
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if re.match(r"_?[a-z][a-z_0-9]*(: [^=]+)? = (\{\}|\[\]|set\(\)|deque\()", line):
                loose.append(f"{f.stem}: {line}")
    assert not loose, "register these with memory.keep: " + "; ".join(loose)
    goals._plan["goal"] = "x"
    watch._faced.add(1)
    memory.forget()
    assert goals._plan["goal"] == "" and not watch._faced


def test_old_letters_that_only_tell_leave_the_screen_and_stay_in_the_history() -> None:
    def letter(i: int, kind: str, tick: int) -> str:
        return f'<li Class="{kind}">\n<ID>{i}</ID>\n<def>X</def>\n<label>L{i}</label>\n<arrivalTick>{tick}</arrivalTick>\n</li>\n'

    save = ("<game><ticksGame>200000</ticksGame><archive><archivables>"
            + letter(1, "StandardLetter", 1000) + letter(2, "ChoiceLetter_AcceptJoiner", 1000) + letter(3, "DeathLetter", 5000)
            + letter(4, "StandardLetter", 190000) + letter(5, "NewQuestLetter", 2000)
            + "</archivables></archive><letterStack>\n<letters>\n<li>Letter_1</li>\n<li>Letter_2</li>\n<li>Letter_3</li>\n"
              "<li>Letter_4</li>\n<li>Letter_5</li>\n</letters>\n<letterQueue />\n</letterStack></game>")
    tidy = games.tidy_letters(save)
    assert re.findall(r"<li>(Letter_\d+)</li>", tidy) == ["Letter_2", "Letter_4"]  # a choice waits; a new one is unread
    assert tidy.count("<arrivalTick>") == 5  # the history keeps them all
    assert games.tidy_letters(tidy) == tidy


def test_the_letter_of_an_ended_quest_leaves_the_screen_at_once() -> None:
    def letter(i: int, quest: int) -> str:
        return (f'<li Class="NewQuestLetter">\n<ID>{i}</ID>\n<def>NewQuest</def>\n<lookTargets IsNull="True" />\n'
                f"<arrivalTick>190000</arrivalTick>\n<quest>Quest_{quest}</quest>\n</li>\n")

    def quest(i: int, ended: bool) -> str:
        return f"<li>\n<id>{i}</id>\n<parts><li Class=\"QuestPart_X\" /></parts>\n<ended>{ended}</ended>\n</li>\n"

    save = ("<game><ticksGame>200000</ticksGame><archive><archivables>" + letter(1, 7) + letter(2, 8)
            + "</archivables></archive><letterStack>\n<letters>\n<li>Letter_1</li>\n<li>Letter_2</li>\n</letters>\n</letterStack>"
            + "<questManager><quests>" + quest(7, True) + quest(8, False) + "</quests></questManager></game>")
    assert re.findall(r"<li>(Letter_\d+)</li>", games.tidy_letters(save)) == ["Letter_2"]  # the other quest goes on


def test_the_mod_dismisses_the_letters_done_with_each_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    on_screen = [
        {"id": 1, "def_name": "NewQuest", "arrival_tick": 99000, "can_dismiss": True, "quest_id": 1, "quest_state": "EndedSuccess"},
        {"id": 2, "def_name": "NewQuest", "arrival_tick": 99000, "can_dismiss": True, "quest_id": 2, "quest_state": "Ongoing"},
        {"id": 3, "def_name": "ThreatBig", "arrival_tick": 80000, "can_dismiss": True},  # the raid is over
        {"id": 4, "def_name": "ThreatBig", "arrival_tick": 99000, "can_dismiss": True},  # it has just come
        {"id": 5, "def_name": "PositiveEvent", "arrival_tick": 30000, "can_dismiss": True},
        {"id": 6, "def_name": "AcceptJoiner", "arrival_tick": 30000, "can_dismiss": True},  # a choice
        {"id": 7, "def_name": "Death", "arrival_tick": 30000, "can_dismiss": False},
    ]
    asked: list[Any] = []

    def game(method: str, path: str, timeout: float = 4, body: Any = None) -> Any:
        asked.append(body)
        return on_screen if method == "GET" else None

    monkeypatch.setattr(engine, "game", game)
    assert letters.tidy(100000) == 3 and asked[-1] == {"letter_ids": [1, 3, 5]} and letters.live()
    watch._attackers[9] = {"down": False}  # somebody is still fighting
    assert not letters.done(on_screen[2], 100000, not watch._standing())


def test_an_older_mod_leaves_the_letters_to_the_passing_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    def game(method: str, path: str, timeout: float = 4, body: Any = None) -> Any:
        raise httpx.HTTPStatusError("no", request=httpx.Request("GET", "http://127.0.0.1"),
                                    response=httpx.Response(404, request=httpx.Request("GET", "http://127.0.0.1")))

    monkeypatch.setattr(engine, "game", game)
    assert letters.tidy(100000) == 0 and not letters.live()


def test_the_ledger_keeps_every_turn_of_a_game() -> None:
    from types import SimpleNamespace

    from rimharness import ledger, stock

    class State(SimpleNamespace):
        def model_dump(self, mode: str, exclude: dict) -> dict:
            assert exclude == ledger.LEAVE_OUT
            return {"colony": {"tick": self.colony.tick}, "colonists": [{"name": "Kopp", "mood": 0.6, "needs": {"food": 0.4}}]}

    def turn(tick: int) -> None:
        ledger.write(State(colony=SimpleNamespace(tick=tick)), f"tick {tick}")

    turn(100)  # no game chosen: nothing written
    assert not ledger.FOLDER.exists()
    engine.write_json(engine.CONFIG, {"game": "Fort: one"})
    stock._have.update({"Steel": 10})
    for tick in (100, 200, 300):
        turn(tick)
    lines = ledger.read("Fort: one")
    assert [x["tick"] for x in lines] == [100, 200, 300] and ledger.path("Fort: one").name == "Fort_ one.jsonl"
    assert lines[0]["stock"]["near"] == {"Steel": 10} and lines[0]["colonists"][0]["needs"] == {"food": 0.4}
    turn(300)  # the same turn played again: replaced
    turn(150)  # loaded back to before 200: what came after did not happen
    assert [x["tick"] for x in ledger.read("Fort: one")] == [100, 150]
    memory.forget()  # a new run of the same game goes on from its file
    turn(400)
    assert [x["tick"] for x in ledger.read("Fort: one")] == [100, 150, 400]
    run = Path(os.environ["RIMHARNESS_RUN_DIR"])  # a run whose progress goes to a copy
    engine.write_json(run / "run.json", {"game": "Fort: one", "save": "Fort: one (AI)"})
    turn(500)
    assert [x["tick"] for x in ledger.read("Fort: one (AI)")] == [100, 150, 400, 500]
    assert [x["tick"] for x in ledger.read("Fort: one")] == [100, 150, 400]
