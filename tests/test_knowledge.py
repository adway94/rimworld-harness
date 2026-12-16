"""Offline tests of what the agents know and ask: guides, questions, tools, quests, goals."""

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
import xml.etree.ElementTree as ET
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
from helpers import FACTS, put


@pytest.mark.skipif(not knowledge.DB.exists(), reason="knowledge base not built")
def test_knowledge_and_prompt(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert knowledge.search("camas")[0].startswith("Bed ")
    assert knowledge.search("butcher table")[0].startswith("TableButcher ")
    goals.write_goal("a wooden cabin")
    put(sandbox, 0, False, (1, "build 3 beds"))
    control._take(control._new())
    prompts.receive("medical_officer", {"questions": ["hospital bed", 3, "", "x", "y"]})
    monkeypatch.setattr(wiki, "look_up", lambda q: "")
    guides.look_up(1)
    p = prompts.extend("medical_officer")
    assert "a wooden cabin" in p and "build 3 beds" in p and "Q: hospital bed" in p and "HospitalBed [Building]" in p


def test_the_game_overrules_a_goal_claimed_as_done() -> None:
    answer = {"goal_met": True, "steps": [
        {"text": "3 beds", "owner": "x", "status": "done", "evidence": "trust me",
         "check": {"type": "building", "defs": ["Bed"], "count": 3}}]}
    goals.adopt(answer, FACTS)
    assert goals._plan["status"] == "active" and goals._plan["steps"][0]["status"] == "doing"
    goals.adopt(answer, {**FACTS, "buildings": {"Bed": 3}})
    assert goals._plan["status"] == "done"


@pytest.mark.parametrize(("check", "met"), [
    ({"type": "room", "beds": 2}, True), ({"type": "room", "beds": 3}, False),
    ({"type": "room", "beds": 1, "count": 3}, False),  # three beds in one barracks are not three bedrooms
    ({"type": "resource", "name": "WoodLog", "count": 100}, True), ({"type": "colonists", "count": 4}, False),
    ({"type": "research", "project": "electricity"}, True), ({"type": "nonsense"}, None), (None, None)])
def test_measure(check: dict | None, met: bool | None) -> None:
    assert goals.measure(check, FACTS)[0] is met


def test_the_quest_reader_cleans_the_game_markup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "game", lambda *a, **k: {"active_quests": [
        {"id": 0, "quest_def": "Beggars", "name": "Young Vagabonds Desire Aid", "state": "Ongoing",
         "expiry_hours": -0.0004, "reward": [],
         "description": "Poor children ask for <color=#D09B61FF>2 medicine</color>.\n\nGive it by right-click."},
        "not a quest"]})
    found = quests.active()
    assert len(found) == 1 and found[0]["type"] == "Beggars"
    assert found[0]["description"] == "Poor children ask for 2 medicine. Give it by right-click."

    def down(*a: object, **k: object) -> None:
        raise ValueError("the game is not answering")

    monkeypatch.setattr(engine, "game", down)
    assert quests.active() == []


def test_the_quest_agent_ships_with_the_team_and_sees_the_quests(monkeypatch: pytest.MonkeyPatch) -> None:
    team = {a.name: a for a in agents.load()}
    assert {"move", "draft", "give"} <= team["quest_runner"].actions
    assert agents.look(list(team.values()))["quest_runner"][0] == "Quests"
    monkeypatch.setattr(quests, "active", lambda: [
        {"name": "Young Vagabonds Desire Aid", "type": "Beggars", "state": "Ongoing",
         "hours_left": -0.0004, "reward": [], "description": "Give 2 medicine."}])
    p = prompts.extend("quest_runner")
    assert "ACTIVE QUESTS" in p and "Young Vagabonds Desire Aid" in p
    assert "ACTIVE QUESTS" not in prompts.extend("medical_officer")
    assert "PEOPLE OF OTHER FACTIONS" not in p  # an older mod cannot say who they are


def test_a_recent_mod_hands_over_what_a_quest_asks_and_an_older_one_says_it_cannot(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="cannot hand items over: say in your summary"):
        quests.give({"colonist_id": "3", "target": 40})
    posts: list = []

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if method == "POST":
            posts.append((path, body))
            if body["receiver_pawn_id"] == 41:
                raise httpx.HTTPStatusError("no", request=httpx.Request("POST", "http://x"), response=httpx.Response(
                    400, json={"errors": ["Yang is not the one asking: give to Pothier (40)"]}))
            return {"count_waiting": 1, "thing_def": "MedicineIndustrial"}
        return [{"id": 3, "name": "Vivo", "is_colonist": True, "faction": "PlayerColony"},
                {"id": 40, "name": "Pothier", "faction": "OutlanderCivil"}, {"id": 41, "name": "Yang", "faction": "OutlanderCivil"},
                {"id": 50, "name": "Raider", "faction": "Pirate", "is_hostile": True}, {"id": 60, "name": "Hare", "is_animal": True}]

    monkeypatch.setattr(engine, "game", game)
    monkeypatch.setattr(engine, "_routes", {quests.GIVE})
    quests.give({"colonist_id": "3", "target": "40"})
    assert posts == [(quests.GIVE, {"pawn_id": 3, "receiver_pawn_id": 40})]
    with pytest.raises(ValueError, match="give to Pothier"):
        quests.give({"colonist_id": "3", "target": 41, "item": 7})
    assert posts[-1][1]["thing_id"] == 7
    assert quests.visitors() == ("PEOPLE OF OTHER FACTIONS ON THE MAP: Pothier (target 40, OutlanderCivil), "
                                 "Yang (target 41, OutlanderCivil).")


def test_a_met_goal_is_consumed() -> None:
    goals.write_goal("a wooden cabin")
    assert goals.seal("a wooden cabin") and goals.read_goal() == ""
    assert not goals.seal("a wooden cabin")  # nothing to consume twice
    goals.write_goal("a stone castle")  # the player changed it while the chief was thinking
    assert not goals.seal("a wooden cabin") and goals.read_goal() == "a stone castle"


def test_guides_fit_the_moment_and_the_player_adds_their_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("FOLDER", tmp_path / "guides"), ("_pieces", []), ("_seen", [])):
        monkeypatch.setattr(guides, name, value)
    monkeypatch.setattr(knowledge, "tips", lambda: [("Tip", "Boomrats explode when they die.")])
    first = lambda q: guides.search(q, 1)[0].title  # noqa: E731
    assert first("Conseguir madera talando") == "Wood runs out" and first("Bob está sangrando") == "Wounds"
    assert first("Pen needed") == "Animals and pens" and first("sembrar arroz") == "How much to plant"
    assert guides.search("boomrats die", 1)[0].source == "game" and not guides.search("zzz qqq")
    assert all(len(p.text) <= guides.LONG and p.about for p in guides.pieces())

    guides.FOLDER.mkdir()
    (guides.FOLDER / "moat.txt").write_text("A moat of deep water around the base stops every raider.", encoding="utf-8")
    assert guides.search("moat around the base", 1)[0].source == "moat.txt"
    assert "- moat: A moat of deep water" in guides.text("moat", 1)


def test_questions_go_to_the_game_the_guides_and_then_the_wiki(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[dict] = []

    def api(**params: object) -> dict:
        asked.append(params)
        if "titles" in params:
            there = {"Deep drill", "Drill"} & set(str(params["titles"]).split("|"))
            return {"query": {"pages": {"-1": {"title": "Nothing", "missing": ""}, **{str(i): {"title": x} for i, x in enumerate(there)}}}}
        return {"parse": {"text": {"*": "<table><p>" + "x " * 90 + "</p></table><p>Nothing about that here, only a long line of other matters.</p>"
                                        "<p>A <b>deep drill</b> digs metals from under the ground &amp; needs power to work.</p>"}}}

    monkeypatch.setattr(knowledge, "search", lambda q, n: [])
    monkeypatch.setattr(knowledge, "facts", lambda defs: [])
    monkeypatch.setattr(stock, "_have", Counter({"Steel": 40}))
    monkeypatch.setattr(stock, "_away", Counter())
    monkeypatch.setenv("RIMHARNESS_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(wiki, "FILE", tmp_path / "wiki.json")
    monkeypatch.setattr(wiki, "_api", api)
    monkeypatch.setattr(wiki, "_quiet_until", [0.0])
    monkeypatch.setattr(engine, "CONFIG", tmp_path / "config.json")
    guides.ask("research_director", ["deep drill", "rice field"])
    guides.look_up(10)
    said = guides.answers("research_director")
    assert "deep drill digs metals from under the ground & needs power" in said and "xx" not in said.replace(" ", "")
    assert "https://rimworldwiki.com/wiki/Deep_drill" in said and "How much to plant" in said
    assert len(asked) == 2  # the guides know about rice: the wiki is not asked
    guides.ask("resource_manager", ["how much steel is left", "¿algo raro?"])
    guides.look_up(9)
    assert "NOW: Steel: 40 near the base" in guides.answers("resource_manager")  # the tools first
    found = [(a["question"], a["found"]) for a in engine.Tail(tmp_path / "harness.jsonl").read()[-1]["asked"]]
    assert found == [("how much steel is left", "tools"), ("¿algo raro?", "")]  # not in English: not for the wiki
    guides.ask("research_director", ["deep drill", "rice field"])
    guides.look_up(10)
    guides.look_up(10)
    assert guides.answers("research_director") == said  # the same turn, thought again
    guides.ask("research_director", ["wiki: deep drill", "wiki: rice", "wiki: how much to plant for rice?"])
    guides.look_up(11)
    assert len(asked) == 3 and "Deep_drill" in guides.answers("research_director")  # kept from before; rice was not

    assert wiki.titles("does a DeepDrill need power")[:3] == ["Does a deep", "A deep drill", "Deep drill need"]
    assert "Solar panel" in wiki.titles("solar panels or batteries") and len(wiki.titles("word " * 90)) <= 50
    assert wiki.look_up("what does a DeepDrill need to work") and len(asked) == 5
    guides.ask("chief", ["¿Dónde queda el taladro profundo?"])
    for who in ("gravship", "centipede", "monolith"):
        guides.ask(who, [f"wiki: {who} {thing}" for thing in ("engine", "armor", "cost")])
    guides.look_up(12)
    assert len(asked) == 5 + guides.PER_TURN

    def busy(**params: object) -> dict:
        asked.append(params)
        raise httpx.HTTPStatusError("slow down", request=httpx.Request("GET", wiki.URL), response=httpx.Response(429))

    monkeypatch.setattr(wiki, "_api", busy)
    assert wiki.look_up("devilstrand") == wiki.look_up("beer") == "" and len(asked) == 6 + guides.PER_TURN  # it leaves the wiki in peace
    monkeypatch.setattr(wiki, "_quiet_until", [0.0])

    engine.write_json(engine.CONFIG, {"wiki": False})
    assert wiki.look_up("gravship") == "" and len(asked) == 6 + guides.PER_TURN


def test_the_ai_writes_in_the_language_of_the_game_unless_told(sandbox: Path) -> None:
    assert engine.language() == "English"  # the game never ran
    for folder, name in (("English", "English"), ("SpanishLatin (Español)", "Latin American Spanish"),
                         ("ChineseSimplified (简体中文)", "Chinese Simplified")):
        engine.PREFS.write_text(f"<PrefsData><langFolderName>{folder}</langFolderName></PrefsData>", encoding="utf-8")
        assert engine.language() == name

    async def go() -> None:
        app = HarnessApp()
        async with app.run_test(size=(140, 50)):
            app.command("/language", "french")
            app.paint()
            assert engine.language() == "French" and "French" in str(app.query_one("#side_text").render())
            app.command("/language", "game")
            assert engine.language() == "Chinese Simplified"

    asyncio.run(go())


def test_the_whole_prompt_of_an_agent_can_be_read(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from felix_agent_sdk.providers.types import ChatMessage, MessageRole

    from rimharness.screens import Reader

    monkeypatch.setattr(engine, "RUNS", sandbox / "runs")
    run = engine.RUNS / "20261215-010000"
    run.mkdir(parents=True)
    monkeypatch.setenv("RIMHARNESS_RUN_DIR", str(run))
    monkeypatch.setattr(control, "KEEP", 2)
    for n in (1, 2, 3):
        control._number[0] = n
        control.keep("construction_planner", [ChatMessage(MessageRole.SYSTEM, "You are the CONSTRUCTION PLANNER"),  # as the SDK sends them
                                              ChatMessage(MessageRole.USER, f"turn {n}: build")])
    control.keep("construction_planner", [{"role": "user", "content": "a raid"}], alarm=True)
    assert sorted(p.name for p in (run / "prompts").iterdir()) == ["t2", "t3"]  # only the last ones stay

    async def go(*typed: str) -> tuple[str, list[str]]:
        app = HarnessApp()
        shown: list[str] = []
        async with app.run_test(size=(140, 50)) as pilot:
            for s in typed:
                app.query_one("#prompt").value = s
                await pilot.press("enter")
                await pilot.pause(0.1)
                if isinstance(app.screen, Reader):
                    shown.append(app.screen.hint + "\n" + app.screen.text)
                    app.screen.dismiss(None)
                    await pilot.pause(0.1)
            return "\n".join(line.text for line in app.query_one("#log", RichLog).lines), shown

    said, shown = asyncio.run(go("/prompt construction", "/prompt Construction 2", "/prompt chief 2", "/prompt dragons", "/prompt construction 9"))
    assert shown[0].startswith("Construction, turn 3: everything it was told") and "=== SYSTEM ===\nYou are the CONSTRUCTION" in shown[0]
    assert shown[0].index("turn 3: build") < shown[0].index("ANSWERING AN ALARM") < shown[0].index("a raid")
    assert "turn 2: build" in shown[1] and "a raid" not in shown[1] and len(shown) == 2
    assert "No prompt of Chief kept for turn 2" not in said and "No prompt of Chief kept yet" in said
    assert "Which agent? /prompt and one of: Chief, Map" in said and "kept for turn 9; there are turns 2, 3." in said


def test_the_map_agent_is_asked_again_only_when_the_map_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import hooks
    said: list[str] = []
    monkeypatch.setattr(control, "report", lambda kind, **kw: said.append(kind))
    monkeypatch.setattr(hooks, "_map", None)

    def state(wall: tuple[int, int], warm: float) -> SimpleNamespace:
        room = SimpleNamespace(model_dump=lambda: {"id": 1, "role_label": "bedroom", "temperature": warm})
        return SimpleNamespace(colony=SimpleNamespace(population=3), map=SimpleNamespace(
            season="spring", structures=[SimpleNamespace(def_name="Wall", position=wall)], zones=[], ore_deposits=[], rooms=[room]))

    assert hooks.map_changed(state((1, 1), 20))
    assert not hooks.map_changed(state((1, 1), 12))  # only the temperature moved
    assert said == ["same_map"]
    assert hooks.map_changed(state((2, 1), 12))  # a wall more


def test_the_tools_answer_with_numbers_and_places(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import places, tools
    monkeypatch.setattr(stock, "_have", Counter({"WoodLog": 120, "MealSimple": 7, "MealFine": 2}))
    monkeypatch.setattr(stock, "_away", Counter({"WoodLog": 300}))
    monkeypatch.setattr(watch, "_people", [
        {"name": "Vivo", "at": (140, 136), "job": "Sow", "skills": {"plants": 9, "construction": 3}},
        {"name": "Bob", "at": (130, 130), "job": "", "skills": {"plants": 2, "construction": 8}}])
    monkeypatch.setattr(layout, "_blocks", [(130, 120, 2)])
    monkeypatch.setattr(knowledge, "facts", lambda defs: [f"{d} [Building]" for d in defs if d in ("Bed", "SleepingSpot")])
    monkeypatch.setattr(knowledge, "menu", lambda m: [("Bed", "Bed [Building]; cost 45 of stuff"), ("SleepingSpot", "SleepingSpot [Building]; cost free")]
                        if m.lower() == "furniture" else [])
    monkeypatch.setattr(knowledge, "menus", lambda: ["Furniture", "Joy"])
    monkeypatch.setattr(places, "_why_not", lambda d: "needs the research ComplexFurniture" if d == "Bed" else "")
    monkeypatch.setattr(supply, "cost", lambda d: (45, "WoodLog", {}) if d == "Bed" else (0, "WoodLog", {}))

    ask = lambda tool, **args: tools.answer(tool, json.dumps(args))  # noqa: E731
    assert ask("count", item="woodlog") == "woodlog: 120 near the base, 300 farther away (colonists walk for those)."
    assert ask("count", item="meals").startswith("meals: 9 near")
    assert ask("best_at", skill="Construction") == "Construction: Bob 8, Vivo 3"
    assert ask("where", name="vivo") == "Vivo is at x=140,z=136, doing Sow."
    assert ask("where", name="A1").startswith("Lot A1: walls x1=130,z1=")
    told = ask("can_build", thing="Bed")
    assert "45 WoodLog" in told and "120 WoodLog" in told and "needs the research ComplexFurniture" in told
    assert "no building named 'Throne'" in ask("can_build", thing="Throne")
    told = ask("buildable", menu="Furniture")
    assert told.startswith("Can be ordered now (1):\nSleepingSpot") and "Bed (needs the research ComplexFurniture)" in told
    assert "Menus: Furniture, Joy" in ask("buildable", menu="Spaceships")
    # a wrong call is answered, never raised: the model reads why and goes on
    assert "could not use those arguments" in tools.answer("count", "{not json")
    assert "could not use those arguments" in ask("count", what="WoodLog")
    assert tools.answer("teleport", "{}") == "There is no tool named teleport."
    assert "can_build" in tools.text("construction_planner") and "best_at" in tools.text("colony_chief") and tools.text("nobody") == ""

    # a question asked in words, in the questions of a plan, gets the same numbers on the next turn
    assert tools.numbers("What does a bed cost, and what research?") == [ask("can_build", thing="Bed")]
    assert tools.numbers("how many woodlog do we have") == [ask("count", item="WoodLog")]
    assert tools.numbers("who is best at construction") == ["construction: Bob 8, Vivo 3"]
    assert tools.numbers("how does fire spread") == tools.numbers("wood") == []


def test_an_agent_asks_its_tools_before_it_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model calls a tool, reads the answer and gives its plan; the rounds are capped."""
    import dataclasses
    from rimharness import tools

    @dataclasses.dataclass(frozen=True)
    class Done:  # like felix's CompletionResult
        content: str
        usage: dict

    reported: list[dict] = []
    monkeypatch.setattr(control, "report", lambda kind, **kw: reported.append({"kind": kind, **kw}))
    monkeypatch.setattr(stock, "_have", Counter({"Steel": 42}))
    monkeypatch.setattr(stock, "_away", Counter())
    sent: list[dict] = []

    def reply(calls: list | None, content: str = "") -> SimpleNamespace:
        msg = SimpleNamespace(content=content, tool_calls=calls,
                              model_dump=lambda **kw: {"role": "assistant", "content": content, "tool_calls": [{"id": "c1"}]})
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                               usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150), model="m")

    call = SimpleNamespace(id="c1", function=SimpleNamespace(name="count", arguments='{"item": "Steel"}'))

    class Client:
        def __init__(self, script: list) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            self.script = script

        async def create(self, **kw: Any) -> Any:
            sent.append(kw)
            return self.script.pop(0)

    def provider(script: list) -> SimpleNamespace:
        client = Client(script)
        return SimpleNamespace(
            _get_async_client=lambda: client,
            _build_create_kwargs=lambda m, t, mx, stop, extra: {"model": "m", "messages": [{"role": "user", "content": m}], **extra},
            _to_completion_result=lambda r: Done(r.choices[0].message.content, {}),
            _translate_error=lambda e: e)

    done = asyncio.run(tools.complete("resource_manager", provider([reply([call]), reply(None, '{"actions": []}')]),
                                      "plan the turn", temperature=0.2, max_tokens=900, extra_body={"x": 1}))
    assert done.content == '{"actions": []}' and done.usage["completion_tokens"] == 100
    assert sent[1]["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": "Steel: 42 near the base, 0 farther away (colonists walk for those)."}
    assert sent[0]["extra_body"] == {"x": 1} and {t["function"]["name"] for t in sent[0]["tools"]} == set(tools.ROLES["resource_manager"])
    assert reported[-1]["kind"] == "tools" and reported[-1]["asked"][0]["tool"] == "count"

    # a model that never stops asking is told to answer: the last round offers no tool
    sent.clear()
    done = asyncio.run(tools.complete("resource_manager", provider([reply([call])] * tools.ROUNDS + [reply(None, "{}")]),
                                      "plan", temperature=0.2, max_tokens=900))
    assert len(sent) == tools.ROUNDS + 1 and sent[-1]["tool_choice"] == "none" and done.content == "{}"
    assert sent[-1]["messages"][-1] == {"role": "user", "content": tools.LAST}


def test_nearest_answers_by_rings_instead_of_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import sites, taming, tools
    monkeypatch.setattr(tools, "_center", [(100, 100)])
    trees = {(x, 100) for x in range(170, 180)} | {(140, 100)}  # one 40 cells away, ten past 70
    monkeypatch.setattr(sites, "tree_cells", lambda: trees)
    said = tools.nearest("trees")
    assert said.splitlines()[1:] == ["- 0-30 cells away: none", "- 30-60 cells away: 1 trees, most at x1=136,z1=96,x2=143,z2=103",
                                     "- 60-100 cells away: 10 trees, most at x1=172,z1=96,x2=179,z2=103", "- over 100 cells away: none"]
    monkeypatch.setattr(taming, "_around", {1: {"kind": "Hare", "at": (105, 100)}, 2: {"kind": "Deer", "at": (110, 100)},
                                            3: {"kind": "Hare", "at": (300, 100)}})
    said = tools.nearest("hunt")
    assert "- 0-30 cells away: 2 wild animals (1 Hare, 1 Deer)" in said and "- over 100 cells away: 1 wild animals" in said
    monkeypatch.setattr(sites, "ore_cells", lambda w: None)
    monkeypatch.setattr(engine, "game", lambda *a, **k: [{"def_name": "ChunkGranite", "position": {"x": 150, "z": 100}},
                                                          {"def_name": "ChunkSlate", "position": {"x": 151, "z": 100}, "is_forbidden": True}])
    said = tools.nearest("chunk")
    assert "- 30-60 cells away: 2 lying on the map (1 ChunkGranite, 1 ChunkSlate forbidden)" in said
    assert tools.nearest("Plasteel") == "No Plasteel anywhere on the map."


def test_materials_compare_what_a_building_would_be(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import tools
    monkeypatch.setattr(knowledge, "facts", lambda defs: {
        "Wall": ["Wall [Building]; size 1x1; menu Structure; cost 5 of stuff (Metallic/Woody/Stony); impassable; hp 300, "
                 "work_to_build 135, flammability 1.0"], "Campfire": ["Campfire [Building]; cost WoodLog 20"]}.get(defs[0], []))
    monkeypatch.setattr(knowledge, "materials", lambda cats: [
        ("Steel", "Steel [Item]; material Metallic: hp x1, flammability x0.4, beauty x1; value 1.9"),
        ("WoodLog", "WoodLog [Item]; material Woody: hp x0.65, work_to_build x0.7, flammability x1; hp 150"),
        ("BlocksGranite", "BlocksGranite [Item]; material Stony: hp x1.7, work_to_build +140 x6.0, flammability x0; hp 200"),
        ("Gold", "Gold [Item]; material Metallic: hp x0.6, beauty +20 x4")])
    monkeypatch.setattr(stock, "_have", Counter({"Steel": 400, "WoodLog": 50}))
    monkeypatch.setattr(stock, "_away", Counter())
    monkeypatch.setattr(tools, "_center", [(100, 100)])
    monkeypatch.setattr(engine, "game", lambda *a, **k: [{"def_name": "ChunkGranite", "position": {"x": 100 + i, "z": 100}}
                                                          for i in range(6)] + [{"def_name": "ChunkGranite", "position": {"x": 900, "z": 100}}])
    said = tools.materials("Wall").splitlines()
    assert said[0].endswith("Walls keep heat in the same whatever they are made of.")
    assert said[1:] == ["- Steel: hp 300, work 135, flammability 0.40; have 400 near, 0 farther",
                        "- WoodLog: hp 195, work 94, flammability 1.00; have 50 near, 0 farther",
                        "- BlocksGranite: hp 510, work 1650, does not burn; have 0 near, 0 farther, and 6 ChunkGranite near the base to cut "
                        "into blocks at a TableStonecutter",
                        "Not in stock: Gold"]
    assert tools.materials("Campfire") == "Campfire is not made of a material of your choice."
    assert tools.materials("Throne") == "There is no building named 'Throne'."


def test_count_finds_the_stone_chunks_the_stock_leaves_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import tools
    things = [{"def_name": "ChunkLimestone", "position": {"x": 10, "z": 10}},
              {"def_name": "ChunkLimestone", "position": {"x": 12, "z": 9}},
              {"def_name": "ChunkGranite", "position": {"x": 15, "z": 10}},
              {"def_name": "ChunkGranite", "position": {"x": 200, "z": 200}},
              {"def_name": "WoodLog", "position": {"x": 10, "z": 10}}]
    monkeypatch.setattr(engine, "game", lambda *a, **k: things)
    tools._center[:] = [(10, 10)]
    assert tools.count("StoneChunks") == "StoneChunks: 3 near the base (2 ChunkLimestone, 1 ChunkGranite), 1 farther away."
    assert tools.count("ChunkGranite") == "ChunkGranite: 1 near the base, 1 farther away (colonists walk for those)."


def test_builders_hear_how_the_game_scores_a_room_s_space(monkeypatch: pytest.MonkeyPatch) -> None:
    n = ET.fromstring("<RoomStatDef><defName>Space</defName><label>space</label><scoreStages><li><label>cramped</label></li>"
                      "<li><minScore>12.5</minScore><label>rather tight</label></li></scoreStages></RoomStatDef>")
    fact = knowledge.describe("RoomStatDef", n)[1]
    assert "stages cramped from 0, rather tight from 12.5" in fact
    monkeypatch.setattr(knowledge, "room_stat", lambda name: fact if name == "Space" else "")
    said = layout._space()
    assert said.startswith("A small lot fits one bedroom") and said.endswith("its stages: cramped from 0, rather tight from 12.5.")


def test_an_animal_says_when_it_turns_on_people() -> None:
    import xml.etree.ElementTree as ET
    ostrich = ET.fromstring("<ThingDef><statBases><Wildness>0.95</Wildness></statBases><race><body>Bird</body>"
                            "<manhunterOnDamageChance>1.00</manhunterOnDamageChance><manhunterOnTameFailChance>0.05</manhunterOnTameFailChance>"
                            "</race></ThingDef>")
    assert knowledge._creature(ostrich) == ["wildness 95.0%", "turns on people when hurt 100% of the time, hunting included",
                                            "turns on people 5% of the times taming fails"]
    hare = ET.fromstring("<ThingDef><race><body>Quadruped</body></race></ThingDef>")
    assert knowledge._creature(hare) == ["wildness 0.0%"]
