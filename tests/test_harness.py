"""Offline tests: no game, no model server."""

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
    agents, alerts, chief, control, engine, games, goals, guides, help, history, knowledge, layout, models, prompts, quests, screens,
    stock, supply, taming, watch, wiki,
)
from rimharness.app import MODES, HarnessApp, Picker, model_rows


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("RIMHARNESS_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(goals, "GOAL", tmp_path / "goal.txt")
    monkeypatch.setattr(agents, "FOLDER", tmp_path / "agents")
    monkeypatch.setattr(layout, "FILE", tmp_path / "layout.json")
    monkeypatch.setattr(games, "SAVES", tmp_path / "saves")
    monkeypatch.setattr(games, "INDEX", tmp_path / "games.json")
    monkeypatch.setattr(games, "BACKUPS", tmp_path / "backups")
    goals._plan.update(goal="", status="active", steps=[], note="")
    chief._turn.update(key=None, priorities=[], tasks={}, plan=None)
    chief._notes.clear()
    goals._last_turn.clear()
    goals._failed.clear()
    monkeypatch.setattr(engine, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(models, "FILE", tmp_path / "models.toml")
    monkeypatch.setattr(engine, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(engine, "PREFS", tmp_path / "Prefs.xml")
    monkeypatch.delenv("RIMHARNESS_LANGUAGE", raising=False)
    monkeypatch.setattr(engine, "GAME", "http://127.0.0.1:9")
    monkeypatch.setattr(control, "_push", 0)
    monkeypatch.setattr(control, "_last", {})
    monkeypatch.setattr(control, "_hurry", False)
    control._started.clear()
    control._taken.clear()
    control._active.clear()
    for name, value in (("_questions", {}), ("_answers", {}), ("_answered", []), ("FOLDER", tmp_path / "guides")):
        monkeypatch.setattr(guides, name, value)
    monkeypatch.setattr(wiki, "FILE", tmp_path / "wiki.json")
    return tmp_path


def put(folder: Path, push: int = 0, paused: bool = False, *orders: tuple[int, str] | tuple[int, str, str]) -> None:
    engine.write_json(folder / "control.json", {
        "push": push, "paused": paused,
        "orders": [{"id": o[0], "text": o[1], "mode": o[2] if len(o) > 2 else "queue"} for o in orders]})


def kinds(folder: Path) -> list[str]:
    return [e["kind"] for e in engine.Tail(folder / "harness.jsonl").read()]


def test_push_cancels_the_turn_and_thinks_again_with_the_order(sandbox: Path) -> None:
    cancelled, seen = [], []

    async def think() -> str:
        seen.append(control.orders())
        if len(seen) == 1:
            put(sandbox, 1, False, (7, "build a wall"))
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
        return "plan"

    put(sandbox)
    assert asyncio.run(control.turn(think, 0)) == "plan"
    assert cancelled == [True] and seen == [[], ["build a wall"]]
    assert kinds(sandbox) == ["thinking", "interrupted", "taken", "thinking"]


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


def test_queue_waits(sandbox: Path) -> None:
    seen, waited = scenario(sandbox)
    assert seen == [["old"], ["old"]] and waited >= 2


def test_steer_joins_without_cancelling_and_hurries_the_next_turn(sandbox: Path) -> None:
    seen, waited = scenario(sandbox, (3, "also this", "steer"))
    assert seen == [["old"], ["also this", "old"]] and waited < 1
    assert "interrupted" not in kinds(sandbox)


def test_steer_that_reaches_everyone_does_not_hurry(sandbox: Path) -> None:
    _, waited = scenario(sandbox, (3, "also this", "steer"), role="map_analyst")
    assert waited >= 2


def test_interrupt_replaces_the_orders_in_force_and_leaves_the_queue(sandbox: Path) -> None:
    seen, waited = scenario(sandbox, (3, "first try", "interrupt"), (4, "only this", "interrupt"))
    assert seen == [["old"], ["only this"], ["only this"]] and waited >= 2
    taken = [e for e in engine.Tail(sandbox / "harness.jsonl").read() if e["kind"] == "taken"]
    assert taken[-1]["dropped"] == ["old", "first try"]
    assert [o["id"] for o in control._new()] == [2]


@pytest.mark.parametrize("mode", ["steer", "interrupt"])
def test_steer_and_interrupt_cut_the_wait(sandbox: Path, mode: str) -> None:
    async def pause() -> None: ...

    put(sandbox, 0, False, (1, "now", mode))
    t = time.monotonic()
    asyncio.run(control.wait(20, pause))
    assert time.monotonic() - t < 2


@pytest.mark.parametrize("answered", [True, False])
def test_an_alarm_is_answered_while_the_turn_keeps_its_time(sandbox: Path, monkeypatch: pytest.MonkeyPatch, answered: bool) -> None:
    monkeypatch.setattr(control, "ALARM_S", 0.5)
    looks, heard = iter(["Ana is hurt"]), []

    async def pause() -> None: ...

    async def answer(reason: str) -> bool:
        heard.append(reason)
        await asyncio.sleep(1)  # the game stands still meanwhile
        return answered

    put(sandbox, 0)
    t = time.monotonic()
    asyncio.run(control.wait(2, pause, lambda: next(looks, ""), answer))
    took = time.monotonic() - t
    assert heard == ["Ana is hurt"] and "alarm" in kinds(sandbox)
    assert took >= 2.9 if answered else took < 1.8  # the game still ran its 2 seconds, or the turn ended there


def test_orders_expire() -> None:
    folder = Path(engine.CONFIG).parent

    async def think() -> list[str]:
        return control.orders()

    async def go() -> list[list[str]]:
        put(folder, 0, False, (1, "x"))
        return [await control.turn(think, i) for i in range(control.ORDER_TURNS + 1)]

    assert asyncio.run(go()) == [["x"]] * control.ORDER_TURNS + [[]]


def test_push_during_the_wait_or_the_execution_cuts_the_wait(sandbox: Path) -> None:
    async def pause() -> None: ...

    put(sandbox, 1)
    t = time.monotonic()
    asyncio.run(control.wait(20, pause))
    assert time.monotonic() - t < 2


def test_pause_holds_until_resumed(sandbox: Path) -> None:
    calls = []

    async def pause() -> None:
        calls.append("game paused")

    async def go() -> None:
        put(sandbox, 0, True)
        held = asyncio.create_task(control.wait(20, pause))
        await asyncio.sleep(0.6)
        assert not held.done() and calls == ["game paused"]
        put(sandbox)
        await asyncio.wait_for(held, 10)

    asyncio.run(go())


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


def test_stopping_does_not_wait_for_a_slow_call() -> None:
    import threading

    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    t = time.monotonic()
    with pytest.raises(engine.Cancelled):
        engine.interruptible(lambda: time.sleep(15), stop)
    assert time.monotonic() - t < 3


def test_app_queue_edit_push_and_run(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def go() -> None:
        app = HarnessApp()
        async with app.run_test(size=(120, 40)) as pilot:
            box = app.query_one("#prompt")

            async def enter(s: str) -> None:
                box.value = s
                await pilot.press("enter")
                await pilot.pause()

            await enter("build a cabin")
            await enter("plant rice")
            await pilot.press("up")  # recall the last one to fix it
            assert box.value == "plant rice" and [o["text"] for o in app.queue] == ["build a cabin"]
            await enter("plant corn")
            await enter("/remove 1")
            assert [o["text"] for o in app.queue] == ["plant corn"]
            await enter("/steer too early")  # without a run there is nothing to steer
            assert app.queue.pop()["mode"] == "queue"
            await enter("/goal survive")
            assert goals.read_goal() == "survive"

            # a run whose RLE is a stand-in process
            run = engine.Run({**app.cfg, "turns": 2})
            run.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            monkeypatch.setattr(run, "start", lambda *a: None)
            app.run_ = run
            app.launch(run, 1, games.Loaded("Test", "", 3, 0))
            box.value = "fire!"
            await pilot.press("ctrl+s")
            c = json.loads((run.dir / "control.json").read_text(encoding="utf-8"))
            assert c["push"] == 1 and [o["text"] for o in c["orders"]] == ["plant corn", "fire!"]
            with open(run.dir / "harness.jsonl", "w", encoding="utf-8") as f:
                f.write(json.dumps({"ts": 1, "kind": "taken", "ids": [o["id"] for o in c["orders"]]}) + "\n")
                f.write(json.dumps({"ts": 2, "kind": "thinking", "turn": 1, "active": []}) + "\n")
            app.poll()
            assert app.queue == [] and app.state.startswith("thinking")
            modes = []
            for _ in range(3):
                await pilot.press("shift+tab")
                modes.append(app.cfg["mode"])
            assert modes == ["steer", "interrupt", "queue"] and app.focused is box
            await enter("/mode steer")
            assert engine.load_config()["mode"] == "steer" and "steer" in str(box.border_title)
            await enter("by mode")
            await enter("/interrupt one off")
            c = json.loads((run.dir / "control.json").read_text(encoding="utf-8"))
            assert [(o["text"], o["mode"]) for o in c["orders"]] == [("by mode", "steer"), ("one off", "interrupt")]
            await enter("/pause")
            assert json.loads((run.dir / "control.json").read_text(encoding="utf-8"))["paused"] is True
            await enter("/stop")
            assert app.run_ is None and run.proc.poll() is not None

            app.pick_model({"off": [], "box": [("m1", ""), ("m2", "loaded")]})
            await pilot.pause()
            assert isinstance(app.screen, Picker)
            await pilot.press("down", "enter")
            await pilot.pause()
            assert (app.cfg["server"], app.cfg["model"]) == ("box", "m2")

    asyncio.run(go())


FACTS = {"day": 3, "colonists": [{}, {}, {}], "stored": {"wood": 120}, "buildings": {"Bed": 2},
         "enclosed_rooms": [{"role": "bedroom", "size": 25, "beds": 2}], "zones": [],
         "research": {"finished": ["Electricity"]}}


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


def test_every_call_from_thread_callback_is_a_plain_method() -> None:
    """Textual wraps the callback in a partial and counts its parameters with inspect.signature,
    which refuses built-in methods: a self.names.update crashed the app on the first turn."""
    cls = ast.parse(inspect.getsource(HarnessApp)).body[0]
    methods = {n.name for n in cls.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
    bad = []
    for node in ast.walk(cls):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "call_from_thread" and node.args):
            cb = node.args[0]
            if not (isinstance(cb, ast.Attribute) and isinstance(cb.value, ast.Name) and cb.value.id == "self"
                    and cb.attr in methods):
                bad.append(ast.unparse(cb))
    assert not bad, f"call_from_thread only takes methods of the app, Textual cannot inspect others: {bad}"


def test_the_side_panel_scrolls() -> None:
    from textual.containers import ScrollableContainer

    async def go() -> None:
        app = HarnessApp()
        async with app.run_test() as pilot:
            side = app.query_one("#side")
            assert isinstance(side, ScrollableContainer)
            app.query_one("#side_text", Static).update(Text("\n".join(str(i) for i in range(400))))
            await pilot.pause()
            assert side.virtual_size.height > side.size.height
            side.scroll_to(y=50, animate=False)
            await pilot.pause()
            assert side.scroll_offset.y == 50

    asyncio.run(go())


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
    assert {"give", "move", "draft"} <= team["quest_runner"].actions
    assert agents.look(list(team.values()))["quest_runner"][0] == "Quests"
    monkeypatch.setattr(quests, "active", lambda: [
        {"name": "Young Vagabonds Desire Aid", "type": "Beggars", "state": "Ongoing",
         "hours_left": -0.0004, "reward": [], "description": "Give 2 medicine."}])
    p = prompts.extend("quest_runner")
    assert "ACTIVE QUESTS" in p and "Young Vagabonds Desire Aid" in p
    assert "ACTIVE QUESTS" not in prompts.extend("medical_officer")


def test_give_hands_items_to_the_pawn_the_quest_names() -> None:
    from rle.orchestration.action_executor import ActionExecutor
    calls: list[tuple] = []

    class FakeClient:
        async def call(self, method: str, path: str, json: dict | None = None) -> None:
            calls.append((method, path, json))

        async def _get(self, path: str) -> list[dict]:
            assert path.startswith("/api/v1/")
            return [{"id": 41622, "name": "Wakark"}]

    ex = ActionExecutor(FakeClient())
    asyncio.run(ActionExecutor._h_give(ex, "", {"target": "Wakark", "def_name": "MedicineIndustrial", "count": 2}))
    assert calls == [("POST", "/api/v1/pawn/edit/inventory",
                      {"pawn_id": 41622, "add_items": [{"def_name": "MedicineIndustrial", "count": 2}]})]
    with pytest.raises(ValueError, match="no pawn"):
        asyncio.run(ActionExecutor._h_give(ex, "", {"target": "Nobody", "def_name": "Medicine", "count": 1}))


def test_a_met_goal_is_consumed() -> None:
    goals.write_goal("a wooden cabin")
    assert goals.seal("a wooden cabin") and goals.read_goal() == ""
    assert not goals.seal("a wooden cabin")  # nothing to consume twice
    goals.write_goal("a stone castle")  # the player changed it while the chief was thinking
    assert not goals.seal("a wooden cabin") and goals.read_goal() == "a stone castle"


def test_failed_orders_come_back_to_every_agent() -> None:
    step = SimpleNamespace(proposals=[SimpleNamespace(role="resource_manager", summary="cut wood")])
    refused = SimpleNamespace(action_type="work_priority", parameters={"type": "Hauling"}, success=False,
                              error="Cannot set priority for disabled work type Hauling on pawn Contreras")
    goals.remember(step, SimpleNamespace(outcomes=[refused]))
    assert goals.last_failures()
    ext = prompts.extend("construction_planner")
    assert "FAILED ORDERS" in ext and "Hauling" in ext
    goals.remember(step, SimpleNamespace(outcomes=[
        SimpleNamespace(action_type="blueprint", parameters=None, success=True, error="")]))
    assert goals.last_failures()  # it is not asked for again as soon as it is out of sight
    for _ in range(goals.REMEMBER_TURNS):
        goals.remember(step, SimpleNamespace(outcomes=[]))
    assert not goals.last_failures() and "FAILED ORDERS" not in prompts.extend("construction_planner")


def test_names_reach_the_screen_through_textual(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "game",
                        lambda *a, **k: [{"id": 1, "name": "Ruta"}, {"id": 2, "name": "Yuki"}])

    async def go() -> None:
        app = HarnessApp()
        async with app.run_test() as pilot:
            app.load_names()
            for _ in range(100):
                await pilot.pause(0.02)
                if app.names:
                    break
            assert app.names == {"1": "Ruta", "2": "Yuki"}

    asyncio.run(go())


def test_closing_while_a_thread_reports_does_not_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    """The thread waited for the app and the app for the thread."""
    async def go() -> None:
        app = HarnessApp()
        async with app.run_test() as pilot:
            def late(*a: object, **k: object) -> list[dict]:
                while app.is_running and not app._closing:
                    time.sleep(0.01)
                return [{"id": 1, "name": "Ruta"}]

            monkeypatch.setattr(engine, "game", late)
            app.load_names()
            await pilot.pause(0.1)

    t = time.monotonic()
    asyncio.run(asyncio.wait_for(go(), 20))
    assert time.monotonic() - t < 10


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


def test_sites_avoid_what_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import sites

    size = 40
    def world(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if "terrain" in path:
            return {"width": size, "height": size, "palette": ["Soil", "WaterDeep", "Granite_Rough"],
                    "grid": [size * 10, 1, size * 5, 2, size * 25, 0]}
        if "buildings" in path:
            return [{"def": "Bed", "position": {"x": 20, "z": 20}, "size": {"x": 1, "z": 2}}]
        if "plants" in path:
            return [{"def_name": "Plant_TreeOak", "position": {"x": 5 + i % 4, "z": 30 + i // 4}} for i in range(16)] + [
                {"def_name": "Plant_TreeAnima", "position": {"x": 21 + i, "z": 22}} for i in range(8)]
        a, b = body["point_a"], body["point_b"]
        return {"issues": {"zones": [{"x": 24, "z": 24}] if a["x"] <= 24 <= b["x"] and a["z"] <= 24 <= b["z"] else []}}

    monkeypatch.setattr(engine, "game", world)
    monkeypatch.setattr(sites, "_ground", {})
    lines = sites._look((20, 20))
    rects = {x.split(" ")[0]: [int(n.split("=")[1].strip(",.")) for n in
                              x.replace(",", " ").split() if n[:3] in ("x1=", "z1=", "x2=", "z2=")] for x in lines}
    squares = [set(sites._cells(tuple(rects[k]))) for k in ("SHELTER", "FARM", "STOCKPILE")]
    assert not (squares[0] & squares[1] or squares[1] & squares[2] or squares[0] & squares[2])
    for s in squares:
        assert not s & {(20, 20), (24, 24)} and min(z for _, z in s) >= 15  # not on the bed, the zone, water or rock
    assert "about 16 trees" in lines[-1]  # never the anima tree
    sites._lines[:] = lines
    out = sites.place("Colony center: (20, 20).\nSHELTER SITE (verified): old\nFARM SITE (verified): old\nZones: none")
    assert "old" not in out and out.startswith("Colony center") and out.endswith("Zones: none")
    sites._lines.clear()
    assert sites.place("as it was") == "as it was"


def test_one_refused_work_type_does_not_lose_the_others() -> None:
    from rle.orchestration.action_executor import ActionExecutor
    from rle.rimapi.client import RimAPIResponseError

    done: list[str] = []

    class Client:
        async def get_work_list(self) -> list[str]:
            return ["Hauling", "Growing", "PlantCutting"]

        async def set_work_priorities(self, cid: str, wanted: dict[str, int]) -> None:
            if "Hauling" in wanted:
                raise RimAPIResponseError(500, '{"errors": ["Cannot set priority for disabled work type Hauling"]}')
            done.extend(wanted)

    with pytest.raises(ValueError, match=r"disabled work type Hauling.*the other 2 were set"):
        asyncio.run(ActionExecutor(Client())._h_work_priority("7", {"Growing": 1, "Hauling": 2, "PlantCutting": 1}))
    assert done == ["Growing", "PlantCutting"]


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


def test_craft_turns_an_order_into_a_bill(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import stock

    game = Bench(monkeypatch)
    stock._craft({"item": "pemmican", "count": 20})  # 16 at a time: two rounds, on the stove with less to do
    assert game.calls.pop() == ("POST", "add?building_id=2", {
        "recipe_def_name": "Make_Pemmican", "repeat_mode": "RepeatCount", "repeat_count": 2})
    stock._craft({"item": "ButcherCorpseFlesh", "keep": 1})
    assert game.calls.pop()[2] == {"recipe_def_name": "ButcherCorpseFlesh", "repeat_mode": "Forever"}

    game.bills = [{"load_id": 9, "recipe_def_name": "Make_Pemmican", "repeat_mode": "TargetCount", "target_count": 10}]
    stock._craft({"item": "Pemmican", "keep": 50})
    assert game.calls.pop() == ("PUT", "update?building_id=1&bill_id=9", {"repeat_mode": "TargetCount", "target_count": 50})
    stock._craft({"item": "Pemmican", "keep": 0})
    assert game.calls.pop()[:2] == ("DELETE", "remove?building_id=1&bill_id=9")

    for item, why in (("Gun_Revolver", "Build one of: FueledSmithy"), ("MealLavish", "research"), ("Nonsense", "no recipe")):
        with pytest.raises(ValueError, match=why):
            stock._craft({"item": item})
    assert not game.calls


def test_stock_counts_what_colonists_can_use(monkeypatch: pytest.MonkeyPatch) -> None:
    from rle.rimapi.schemas import ResourceData

    from rimharness import stock

    def thing(name: str, n: int, x: int, **more: object) -> dict:
        return {"def_name": name, "stack_count": n, "position": {"x": x, "z": 50}, **more}

    things = [thing("Steel", 10, 50), thing("Steel", 500, 240), thing("Silver", 800, 55), thing("MealSimple", 2, 50),
              thing("MealSurvivalPack", 9, 51), thing("WoodLog", 5, 50, is_forbidden=True), thing("Plant_Grass", 1, 50)]
    monkeypatch.setattr(stock, "_ask", lambda method, path, body=None: things if "things" in path else [])

    class State(SimpleNamespace):
        def model_copy(self, update: dict) -> "State":
            return State(**{**vars(self), **update})

    told = ResourceData(food=1, medicine=0, steel=1, wood=0, components=0, silver=11935, power_net=0, items={"total": 1400})
    state = State(map=SimpleNamespace(terrain=SimpleNamespace(colony_center=(50, 50))), colonists=[1, 2, 3], resources=told)
    real = asyncio.run(stock.survey(state)).resources
    assert (real.steel, real.silver, real.wood, real.items["MealSurvivalPack"]) == (10, 800, 0, 9)
    said = stock.text(False)
    assert "Steel: 10, reserve 120 -> LOW (500 more far away)" in said and "meals ready to eat: 11, reserve 12 -> LOW" in said
    assert "WORKBENCHES" not in said and "none built yet" in stock.text(True)

    def down(*a: object) -> None:
        raise ValueError("the game is not answering")

    monkeypatch.setattr(stock, "_ask", down)
    assert asyncio.run(stock.survey(state)) is state and stock.text(False) == ""


def test_give_looks_at_the_real_stock(monkeypatch: pytest.MonkeyPatch) -> None:
    """It used to look at a list that RLE leaves empty, and refused everything."""
    from rle.orchestration import game_loop
    from rle.orchestration.action_executor import ActionExecutor

    sent: list[dict] = []

    class Client:
        async def call(self, method: str, path: str, json: dict | None = None) -> None:
            sent.append(json or {})

    monkeypatch.setattr(game_loop, "_rimharness", lambda: SimpleNamespace(available=lambda item: 30))
    order = {"target_pawn_id": "5", "def_name": "MedicineIndustrial"}
    asyncio.run(ActionExecutor(Client())._h_give("", {**order, "count": 2}))
    with pytest.raises(ValueError, match="has 30 MedicineIndustrial, not 31"):
        asyncio.run(ActionExecutor(Client())._h_give("", {**order, "count": 31}))
    assert len(sent) == 1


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
        layout._scanned.clear()
        monkeypatch.setattr(engine, "game", self.game)
        monkeypatch.setattr(sites, "_ground", {})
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
            return [{"def": d, "position": {"x": x, "z": z}, "size": {"x": 1, "z": 1}} for d, x, z in self.stands]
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


def test_lots_share_walls_and_keep_their_doors(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    lots = {n: (r, d) for n, r, d in layout._lots()}
    assert layout.free_lots() == ["A1", "A2", "A3", "A4", "A5", "A6"]
    first, second = world.order(lot="A1"), world.order(lot="a2")
    assert (len(first), len(second)) == (24, 17) and first[lots["A1"][1]] == second[lots["A2"][1]] == "Door"
    with pytest.raises(ValueError, match="nothing to add"):
        layout.room({"lot": "A1"})
    with pytest.raises(ValueError, match="no lot Z9. Lots: A1"):
        layout.room({"lot": "Z9"})

    layout._look((60, 60))  # next turn, or the next run: the orders are remembered and the lots do not move
    assert {n: (r, d) for n, r, d in layout._lots()} == lots and "A1" not in layout.free_lots()
    said = layout.text(True)
    assert "- A1 (inside" in said and "walls or doors still to build: 24" in said and "PROBLEMS" not in said
    assert "DRAWING" not in layout.text(False)
    world.plans.clear()  # the player took the plans away, or loaded an older save
    layout._look((60, 60))
    assert "A1" in layout.free_lots()

    for lot in ("A1", "A2", "A3", "A4", "A5"):
        world.order(lot=lot)
    world.build()
    layout._look((60, 60))
    assert len(layout._blocks) == 2 and "B1" in layout.free_lots() and not layout._seen["problems"]
    assert len(layout.reserved()) == 2 * 19 * 16


def test_a_door_never_opens_against_a_wall(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    world.order(x1=50, z1=50, x2=54, z2=54, door_x=54, door_z=52)
    other = world.order(x1=55, z1=50, x2=59, z2=54, door_x=55, door_z=52)  # its door would face the first one's
    assert other[55, 52] == "Door" and list(other.values()).count("Door") == 2  # one to the neighbor, one to go out
    world.build()
    layout._look((60, 60))
    doors = [(x, z) for d, x, z in world.stands if d == "Door"]
    assert not layout._seen["problems"], layout._seen["drawing"]

    # whoever walks over a planned door of a neighbor leaves it there
    third = world.order(x1=50, z1=54, x2=54, z2=58, door_x=52, door_z=58)
    assert not set(third) & set(doors)


def test_whoever_is_shut_in_gets_a_way_out(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    world.stands = [("Wall", x, z) for x in range(50, 55) for z in range(50, 55) if x in (50, 54) or z in (50, 54)]
    world.people = {"Bob": (52, 52), "Vivo": (60, 60)}
    layout._look((60, 60))
    assert len(layout._seen["problems"]) == 1
    problem = layout._seen["problems"][0]
    assert problem.startswith("Bob IS SHUT IN at x=52,z=52") and "blueprint Door at" in problem and "@" in layout._seen["drawing"]
    x, z = (int(n) for n in re.search(r"Door at x=(\d+),z=(\d+)", problem).groups())
    assert ("Wall", x, z) in world.stands and not layout._corner((50, 50, 54, 54), (x, z))

    layout.building({"def_name": "Door", "x": x, "z": z})  # a door may take the place of a wall
    world.plans[x, z] = "Door"
    layout._look((60, 60))
    assert f"the door ordered at x={x},z={z} lets them out" in layout._seen["problems"][0]
    world.stands.remove(("Wall", x, z))
    world.build()
    layout._look((60, 60))
    assert not layout._seen["problems"]


def test_furniture_goes_where_the_game_would_allow_it(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    world.order(x1=50, z1=50, x2=56, z2=56, door_x=53, door_z=50)
    world.build()
    layout._look((60, 60))
    with pytest.raises(ValueError, match="Wall is at x=50,z=52") as refused:  # the mod would tear the wall down
        layout.building({"def_name": "Bed", "x": 50, "z": 52})
    x, z = (int(n) for n in re.search(r"Free spot: x=(\d+),z=(\d+)", str(refused.value)).groups())
    layout.building({"def_name": "Bed", "x": x, "z": z})
    assert 51 <= x <= 55 and {(x, z), (x, z + 1)} <= layout._plans.keys()
    with pytest.raises(ValueError, match="Bed is at"):
        layout.building({"def_name": "Campfire", "x": x, "z": z + 1})


def test_footprints_match_the_game() -> None:
    assert layout.footprint(10, 10, (1, 2)) == [(10, 10), (10, 11)]
    assert layout.footprint(10, 10, (1, 2), 1) == [(10, 10), (11, 10)]
    assert layout.footprint(10, 10, (1, 2), 2) == [(10, 9), (10, 10)]
    assert layout.footprint(10, 10, (3, 2))[0] == (9, 10) and len(layout.footprint(10, 10, (3, 2))) == 6


def test_demolishing_keeps_what_others_need(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    world.order(lot="A1")
    world.order(lot="A2")
    world.build()
    planned = world.order(lot="A6")
    lots = {n: r for n, r, _ in layout._lots()}
    world.extra[next(iter(planned))] = "Human"  # somebody walks over one of the plans
    world.stands += [("Campfire", lots["A2"][0] + 2, lots["A2"][1] + 2)]
    layout._look((60, 60))
    said = layout.text(True)
    assert "KEEP: the only place to cook" in said and "A6 (inside" in said and "Not started: demolish cancels it" in said

    layout.demolish({"room": "a1"})
    gone = {(x, z) for what, x, z in world.removed if what == "designate"}
    assert len(gone) == 17 and not gone & set(layout._edge(lots["A2"]))  # the shared wall stays
    world.removed.clear()
    layout.demolish({"room": "A6"})
    assert len(world.removed) == 23 and {w for w, _, _ in world.removed} == {"destroy"}  # never on top of a person
    assert next(iter(planned)) not in {(x, z) for _, x, z in world.removed}
    with pytest.raises(ValueError, match="no room X1. Rooms: A2"):
        layout.demolish({"room": "X1"})



def test_neighbors_that_go_leave_no_wall_behind_and_no_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    for lot in ("A1", "A2", "A3"):
        world.order(lot=lot)
    world.build()
    layout._look((60, 60))
    lots = {n: set(layout._edge(r)) for n, r, _ in layout._lots()}
    layout.demolish({"room": "A1"})
    layout._look((60, 60))  # the next turn its walls still stand, and nobody took them down yet
    assert "COMING DOWN: 17 walls" in layout.text(True) and "A1 (inside" not in layout.text(True)
    layout.demolish({"room": "A2"})
    gone = {(x, z) for _, x, z in world.removed}
    assert gone == (lots["A1"] | lots["A2"]) - lots["A3"]  # the wall they shared goes too, the one of A3 stays

    world.removed.clear()
    with pytest.raises(ValueError, match="nothing to add"):  # its walls only lose the mark: no need to build them again
        layout.room({"lot": "A2"})
    stay = {(x, z) for _, x, z in world.removed}
    assert stay == lots["A2"] - lots["A3"] and not layout._leaving & lots["A2"]
    layout._look((60, 60))
    assert "A2 (inside" in layout.text(True) and "A3 (inside" in layout.text(True)
    world.stands = [s for s in world.stands if s[1:] not in gone - stay]
    layout._look((60, 60))
    assert not layout._leaving and "COMING DOWN" not in layout.text(True) and "LOOSE" not in layout.text(True)

    layout.marked({"type": "Deconstruct", "x1": 0, "z1": 0, "x2": 119, "z2": 119})  # an agent's own order counts too
    assert layout._leaving == lots["A2"] | lots["A3"]
    layout.marked({"type": "remove-all", "x1": 0, "z1": 0, "x2": 119, "z2": 119})
    world.stands += [("Wall", 62, z) for z in range(58, 61)]
    layout._look((60, 60))
    assert not layout._leaving and "get material back: x1=62,z1=58,x2=62,z2=60." in layout.text(True)


def test_a_plan_that_could_not_be_erased_goes_later(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    planned = world.order(lot="A1")
    busy, built = sorted(planned)[:2]
    world.extra |= {busy: "WoodLog", built: "Human"}
    layout._look((60, 60))
    layout.demolish({"room": "A1"})
    assert len(world.removed) == 22 and layout._unwanted == {busy, built}
    world.plans = {busy: "Wall"}
    world.stands = [("Wall", *built)]
    world.extra, world.removed = {}, []
    layout._look((60, 60))
    assert sorted(world.removed) == [("designate", *built), ("destroy", *busy)] and not layout._unwanted
    assert layout._leaving == {built} and not layout._plans and "A1 (inside" not in layout.text(True)


def test_floors_come_last(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    world.order(lot="A1")
    layout._look((60, 60))
    world.build()
    inside = {n: (r[0] + 3, r[1] + 3) for n, r, _ in layout._lots()}["A1"]
    world.stands.append(("TorchLamp", *inside))
    layout._look((60, 60))
    assert "To do: a floor" in layout.text(True)
    with pytest.raises(ValueError, match="did not take Marble"):
        layout.floor({"room": "A1", "def_name": "Marble"})
    layout.floor({"room": "A1"})
    assert len(world.plans) == 25
    layout._look((60, 60))
    assert not layout._plans  # a floor on its way is not a wall
    assert "its floor, ordered, 25 cells to go" in layout.text(True) and supply.bill() == {"WoodLog": 75}
    with pytest.raises(ValueError, match="laid or ordered"):
        layout.floor({"room": "A1"})
    world.floors, world.plans, blocks = set(world.plans), {}, list(layout._blocks)
    from rimharness import sites
    sites._ground.clear()  # the next run, with the soil under the floor gone
    layout._look((60, 60))
    assert layout._blocks == blocks and "Complete" in layout.text(True)
    assert not layout._laying and not supply.bill()
    with pytest.raises(ValueError, match="has a floor already"):
        layout.floor({"room": "A1"})


def test_plans_from_before_are_found_once(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    world.stands = [("Wall", x, 50) for x in range(50, 54)]
    world.plans = {(54, 50): "Wall", (51, 49): "Bed"}
    layout._look((60, 60))
    assert layout._plans == world.plans
    world.plans[55, 50] = "Wall"
    layout._look((60, 60))
    assert (55, 50) not in layout._plans  # it would cost seconds every turn


def test_the_urgent_order_wins_a_conflict() -> None:
    """Models write 10 for an emergency and RLE read it as the least important."""
    from rle.agents.actions import Action, ActionPlan
    from rle.harness.felix.agents.base_role import _ACTION_PLAN_SCHEMA_EXAMPLE
    from rle.orchestration.action_resolver import ActionResolver

    def plan(role: str, *orders: tuple[int, str, dict]) -> ActionPlan:
        return ActionPlan(role=role, tick=0, actions=[
            Action(action_type=kind, target_colonist_id="1" if kind == "work_priority" else None, parameters=p, priority=n)
            for n, kind, p in orders])

    plans = [plan("construction_planner", (10, "work_priority", {"Construction": 1}), (9, "blueprint", {"def_name": "Door", "x": 1, "z": 1})),
             plan("resource_manager", (2, "work_priority", {"Construction": 4, "Growing": 1}), (3, "blueprint", {"def_name": "Wall", "x": 5, "z": 5}))]
    calm = SimpleNamespace(threats=[], colonists=[], colony=SimpleNamespace(tick=0))
    merged, _ = ActionResolver().resolve(plans, calm)  # type: ignore[arg-type]
    work = next(a for a in merged.actions if a.action_type == "work_priority")
    assert work.parameters == {"Construction": 1, "Growing": 1}
    assert [a.parameters["def_name"] for a in merged.actions if a.action_type == "blueprint"] == ["Door", "Wall"]
    assert "10 = most urgent" in _ACTION_PLAN_SCHEMA_EXAMPLE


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


def test_the_chief_sends_only_the_work_that_changes(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    answer = json.dumps({"priorities": ["wood"], "tasks": {"resource_manager": "Cut 10 trees", "quest_runner": None}, "work": {
        "bob": {"PlantCutting": 1, "Hauling": 3}, "8": {"Cooking": 1}, "Nobody": {"Mining": 1}}})
    crew, state = lead(monkeypatch, answer, {"7": {"PlantCutting": 3, "Hauling": 3}, "8": {"Cooking": 1}})
    plan = asyncio.run(chief.review(crew, state))
    assert [(a.target_colonist_id, a.parameters) for a in plan.actions] == [("7", {"PlantCutting": 1})]
    assert all(a.ALLOWED_ACTIONS == {"craft", "no_action"} for a in crew._role_agents)
    assert "Can't do: Firefighter" in crew.asked[0] and "Ana: skills none. Set to 1: Cooking" in crew.asked[0]
    assert "YOUR TASK: Cut 10 trees" in prompts.extend("resource_manager")
    assert "nothing this turn" in prompts.extend("quest_runner") and "CHIEF" not in prompts.extend("map_analyst")
    assert asyncio.run(chief.review(crew, state)) is plan and len(crew.asked) == 1  # thinking again, nothing new for it
    control._active.append({"id": 1, "text": "hide", "left": 2})
    asyncio.run(chief.review(crew, state))
    assert len(crew.asked) == 2 and "<<<hide>>>" in crew.asked[1] and "1. wood" not in crew.asked[1]


def test_without_a_chief_everyone_sets_work_again(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good = json.dumps({"priorities": ["wood"], "tasks": {}})
    crew, state = lead(monkeypatch, good, {})
    asyncio.run(chief.review(crew, state))
    assert "work_priority" not in crew._role_agents[0].ALLOWED_ACTIONS
    bad, state = lead(monkeypatch, "I would rather not", {})
    bad._role_agents, state.colony.tick = crew._role_agents, 2
    assert asyncio.run(chief.review(bad, state)) is None
    assert "work_priority" in crew._role_agents[0].ALLOWED_ACTIONS and "CHIEF" not in prompts.extend("resource_manager")
    assert kinds(sandbox) == ["chief", "alerts", "chief_error", "alerts"]
    assert len(bad.asked) == 2 and "YOUR PREVIOUS ANSWER WAS NO USE" in bad.asked[1] and "I would rather not" in bad.asked[1]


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


@pytest.mark.parametrize(("job", "params", "sent"), [
    ("LayDown", {}, ["rest"]),
    ("LayDown", {"bed_rest": False}, [True, False]),
    ("Sow", {"bed_rest": False}, []),  # up already: do not interrupt the work
])
def test_ending_a_rest_gets_them_up(job: str, params: dict, sent: list) -> None:
    from rle.orchestration.action_executor import ActionExecutor

    said: list = []

    class Client:
        async def assign_bed_rest(self, cid: str, bed_building_id: int | None = None) -> None:
            said.append("rest")

        async def draft_colonist(self, cid: str, on: bool) -> None:
            said.append(on)

    executor = ActionExecutor(Client())  # type: ignore[arg-type]
    executor._tick_state = SimpleNamespace(colonists=[SimpleNamespace(colonist_id="7", current_job=job, is_drafted=False)])
    asyncio.run(executor._h_bed_rest("7", params))
    assert said == sent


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


def test_what_is_ordered_is_priced_and_someone_gets_it(monkeypatch: pytest.MonkeyPatch, sandbox: Path) -> None:
    world, have = Ground(monkeypatch), Counter({"WoodLog": 30, "Steel": 500})
    layout._look((60, 60))
    world.order(lot="A1")
    world.order(lot="A2", stuff_def="BlocksGranite")
    layout.building({"def_name": "Campfire", "x": 10, "z": 10})
    world.plans[10, 10] = "Campfire"
    layout._look((60, 60))  # the next turn remembers what each one is made of
    assert supply.bill() == {"WoodLog": 24 * 5 + 20 + 20, "BlocksGranite": 17 * 5 + 20}

    monkeypatch.setattr(stock, "_have", have)
    monkeypatch.setattr(stock, "_away", Counter({"WoodLog": 6}))
    monkeypatch.setattr(stock, "_tables", lambda: [{"thing_def": "Campfire"}])
    monkeypatch.setattr(stock, "makers", lambda item: ["TableStonecutter"])
    monkeypatch.setattr(supply, "_needs", [])
    supply._look((60, 60))
    said = supply.text()
    assert "WoodLog: 36 of 160 (6 of them far away, hauling brings them) -> 124 TO GET. resource_manager has it as a task: designate_area Harvest" in said
    assert "BlocksGranite: 0 of 105 -> 105 TO GET. construction_planner has it as a task: it is made at TableStonecutter" in said
    assert "Steel (500 to spare)" in said
    assert "WoodLog: 36 of 160, 124 to go" in supply.task("resource_manager") and not supply.task("medical_officer")
    have["WoodLog"], have["BlocksGranite"] = 154, 105
    supply._needs.clear()
    supply._look((60, 60))
    assert "enough" in supply.text() and "TO GET" not in supply.text() and not supply.task("resource_manager")


def test_costs_come_from_the_game(monkeypatch: pytest.MonkeyPatch) -> None:
    said = {"Table": "Table [Building]; size 3x1; cost 75 of stuff (Metallic/Woody) + Steel 30; hp 1",
            "Cooler": "Cooler [Building]; size 1x1; cost Steel 90, ComponentIndustrial 3; hp 2", "Spot": "Spot; cost free; hp 3"}
    monkeypatch.setattr(knowledge, "facts", lambda names: [said[n] for n in names])
    assert supply.cost("Table") == (75, "WoodLog", {"Steel": 30})
    assert supply.cost("Cooler") == (0, "WoodLog", {"Steel": 90, "ComponentIndustrial": 3}) and supply.cost("Spot")[::2] == (0, {})


def test_miners_are_sent_to_ore_they_can_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import sites

    at = lambda x, z: z * 100 + x  # noqa: E731
    buried = [at(x, z) for x in range(48, 53) for z in range(48, 53)]
    shell = [at(x, z) for x in range(47, 54) for z in range(47, 54) if at(x, z) not in buried]
    ores = {"granite": {"cells": shell}, "mineable_components_industrial": {"cells": [*buried, at(80, 80), at(81, 80)]}}
    monkeypatch.setattr(engine, "game", lambda *a, **k: {"map_width": 100, "ores": ores})
    (x1, z1, x2, z2), n = sites.vein("ComponentIndustrial", (50, 50))
    assert x1 <= 80 <= x2 and z1 <= 80 <= z2 and n == 2
    assert sites.vein("Steel", (50, 50)) is None


def test_what_is_not_researched_comes_back_with_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    Ground(monkeypatch)
    said = {"Battery": "Battery [Building]; size 1x1; requires research Electricity, Batteries; hp 100"}
    monkeypatch.setattr(knowledge, "facts", lambda names: [said[n] for n in names if n in said])
    monkeypatch.setattr(layout, "_researched", [{"Electricity"}])
    layout._look((60, 60))
    with pytest.raises(ValueError, match=r"needs the research Batteries \(research_target\)"):
        layout.building({"def_name": "Battery", "x": 10, "z": 10})
    layout.building({"def_name": "Campfire", "x": 10, "z": 10})
    layout._researched[0].add("Batteries")
    layout.building({"def_name": "Battery", "x": 12, "z": 10})
    layout._researched.clear()  # the game did not say: it is not for us to refuse
    assert layout.locked("Battery") == []


@pytest.fixture
def watched(monkeypatch: pytest.MonkeyPatch) -> dict:
    """What the game answers to the watch, starting from nothing known."""
    from collections import deque

    for name, value in (("_before", {}), ("_events", deque()), ("_news", []), ("_told", []), ("_said", {}), ("_turn", [0]),
                        ("_targets", []), ("_attackers", {}), ("_kinds", {}), ("_people", []), ("_weapons", []), ("_listening", [None]), ("_alarm", {}), ("_faced", set()), ("_answering", {})):
        monkeypatch.setattr(watch, name, value)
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


def test_a_turn_is_cut_by_what_is_new(watched: dict) -> None:
    people = [{"name": "Ana", "health": 1.0, "hunger": 0.1}, {"name": "Leo", "health": 0.9, "hunger": 0.5}]
    alerts = [{"label": "Low food", "priority": "High"}]
    watched.update(colonists=people, alerts=alerts)
    assert watch.trouble() == ""  # it never had a first look
    watch.start()
    alerts.append({"label": "Low medicine", "priority": "High"})
    assert watch.trouble() == ""  # what was there already, or is minor, does not count
    people[1]["hunger"] = 0.05
    assert watch.trouble() == "Leo is starving"
    people[1]["health"] = 0.5
    assert watch.trouble() == "Leo is hurt"
    people[1].update(health=0.9, hunger=1)
    alerts.append({"label": "Raid", "priority": "Critical"})
    assert watch.trouble() == "Raid"
    people[1]["health"] = 0.5
    assert watch.trouble() == ""  # it ended a turn already: the fight goes on without stopping at every wound
    people.pop()
    assert watch.trouble() == "Leo is no longer with the colony"


def test_what_the_game_announces(watched: dict) -> None:
    def message(text: str, kind: str, **target: str) -> None:
        watch._events.append(("message_received", {"message": {"text": text, "def": kind}, "targets": target}))

    message("Game saved as: Home", "SilentInput")
    message("Visitors are leaving.", "NeutralEvent")
    assert watch.trouble() == ""
    message("Critical alert: Colonist needs rescue", "ThreatBig", primaryLabel="Bob<color=#999>, Settler</color>", primaryPos="(128, 0, 126)")
    assert watch.trouble() == "Critical alert: Colonist needs rescue (Bob, Settler) at x=128,z=126"
    message("Critical alert: Colonist needs rescue", "ThreatBig", primaryLabel="Bob, Settler", primaryPos="(129, 0, 126)")
    assert watch.trouble() == ""
    for _ in range(watch.AGAIN):
        watched.update(colonists=[], alerts=[])
        watch.start()
    message("Critical alert: Colonist needs rescue", "ThreatBig", primaryLabel="Bob, Settler", primaryPos="(129, 0, 126)")
    assert "rescue" in watch.trouble()
    assert "Visitors are leaving." in watch._news and not any("saved" in x for x in watch._news)


def test_an_alarm_calls_only_the_agents_it_concerns(watched: dict) -> None:
    team = [SimpleNamespace(name="defense", actions={"attack", "draft"}), SimpleNamespace(name="medic", actions={"tend"}),
            SimpleNamespace(name="farmer", actions={"growing_zone"})]

    def owner(label: str) -> str:
        return "farmer" if label == "Blight" else ""

    people = [{"name": "Ana", "health": 1.0, "hunger": 0.5}]
    watched.update(colonists=people, alerts=[])
    watch.start()
    people[0]["hunger"] = 0.05
    assert watch.trouble() == "Ana is starving" and watch.answers(team, owner) == ["farmer"]
    people[0]["health"] = 0.5
    assert watch.trouble() == "Ana is hurt" and watch.answers(team, owner) == ["medic"]
    watch._attackers[7] = {"name": "mad raccoon", "def": "Raccoon", "down": False, "at": (1, 1), "health": 1.0, "did": ""}
    assert watch.answers(team, owner) == ["medic", "defense"]  # hurt by somebody still standing
    watch._alarm.update(kind="threat")
    assert watch.answers(team, owner) == ["defense"]
    watch._people.append({"id": 1, "name": "Ana", "job": "AttackMelee", "at": (2, 2), "health": 0.5, "skills": {}})
    assert watch.answers(team, owner) == ["defense"]  # fighting, but the agents never heard of this one
    assert "mad raccoon" in watch.text()
    assert watch.answers(team, owner) == []  # already in hand
    watch._alarm.update(kind="hurt")
    assert watch.answers(team, owner) == ["medic"]  # the wound still needs care
    watch._attackers[8] = {"name": "boar", "def": "Boar", "down": False, "at": (3, 3), "health": 1.0, "did": ""}
    watch._alarm.update(kind="threat")
    assert watch.answers(team, owner) == ["defense"]  # one more joined
    watch._alarm.update(kind="alert", alert="Blight")
    assert watch.answers(team, owner) == ["farmer"]
    watch._alarm.update(alert="Colonist needs rescue")
    assert watch.answers(team, owner) is None  # nobody was left with it: everybody thinks again
    watch._alarm.update(kind="gone")
    assert watch.answers(team, owner) is None
    watch._events.append(("message_received", {"message": {"text": "Critical alert: Blight", "def": "ThreatBig"}, "targets": {}}))
    assert watch.trouble() == "Critical alert: Blight" and watch.answers(team, owner) == ["farmer"]  # an alert, not an attack
    watched["alerts"] = [{"label": "Blight", "priority": "Critical"}]
    assert watch.trouble() == ""  # the same alert, now on the screen: it was answered already
    watch.answering("Ana is hurt", ["medic", "defense"])
    assert "Ana is hurt" in watch.alarm_text("medic") and "Only you and defense" in watch.alarm_text("medic")
    assert watch.alarm_text("farmer") == ""
    watch.answered()
    assert watch.alarm_text("medic") == ""


def test_attackers_are_found_by_the_wounds_they_leave(watched: dict) -> None:
    def beast(i: int, kind: str, x: int) -> dict:
        return {"id": i, "thing_id": i, "health": 1, "def_name": kind, "label": kind.lower(), "categories": ["Animals"],
                "position": {"x": x, "y": 0, "z": 10}}

    def person(i: int, name: str, x: int, job: str, *wounds: dict) -> dict:
        return {"colonist": {"id": i, "name": name, "health": 0.9, "position": {"x": x, "y": 0, "z": 10}},
                "colonist_work_info": {"skills": [{"name": "Melee", "level": 5}], "current_job": job},
                "colonist_medical_info": {"hediffs": list(wounds)}}

    beasts = [beast(7, "Squirrel", 12), beast(8, "Squirrel", 30), beast(9, "Cat", 11)]
    bite = {"source_def_name": "Squirrel", "age_ticks": 100}
    knife = {"thing_id": 50, "label": "knife", "def_name": "MeleeWeapon_Knife", "categories": ["WeaponsMelee"], "position": {"x": 14, "z": 10}}
    rifle = {"thing_id": 51, "label": "rifle", "def_name": "Gun_Rifle", "categories": ["WeaponsRanged"], "position": {"x": 15, "z": 10}}
    watched.update(detailed=[person(1, "Ana", 10, "Sow"), person(2, "Leo", 40, "Wait_Combat")], pawns=beasts, beasts=beasts,
                   things=[knife, rifle, {**rifle, "thing_id": 52, "is_forbidden": True}], inventory={"equipment": []},
                   colonists=[{"id": 1, "position": {"x": 10, "z": 10}}])

    def look(tick: int) -> None:
        watch._look(tick)
        watch._arms()

    look(1000)
    assert "Ana (id 1, Melee 5, Shooting ?): unarmed" in watch.armory() and "knife (weapon 50, melee)" in watch.armory()
    assert "STILL DRAFTED: Leo" in watch.text()
    old = {"source_def_name": "Cat", "age_ticks": watch.FRESH + 1}
    watched["detailed"][0] = person(1, "Ana", 10, "Sow", bite, old)
    look(2000)
    assert watch.armory() == ""  # the danger says it already
    said = watch.text()
    assert "squirrel (target 7) at x=12,z=10, health 100%, wounded Ana just now" in said and "target 8" not in said and "cat" not in said
    assert said.index("Ana (id 1)") < said.index("Leo (id 2)") and "Melee 5" in said
    assert "knife (weapon 50, melee)" in said and "weapon 51, ranged" in said and "52" not in said

    with pytest.raises(ValueError, match="Enemies now: squirrel 7"):
        watch.attack({"colonist_id": "1", "target": "the squirrel"})
    watched["pawns"] = [*beasts, {"id": 1, "position": {"x": 60, "z": 10}}]
    watch.attack({"colonist_id": "1", "target": 7, "weapon": 50})
    assert [(b["job_def"], b["target_thing_id"], b["queue"]) for _, b in watched["posts"]] == [("Equip", 50, False), ("AttackMelee", 7, True)]
    watched["posts"].clear()
    watched["inventory"] = {"equipment": [rifle]}
    watch.attack({"colonist_id": "1", "target": 7})
    assert watched["posts"] == [("status", {"pawn_id": 1, "is_drafted": True}), (
        "job", {"pawn_id": 1, "job_def": "Goto", "queue": False, "target_position": {"x": 27, "y": 0, "z": 10}})]

    beasts[0]["health"] = 0.05
    look(2100)
    assert "health 5%" in watch.text()  # it may be running still
    look(2600)
    assert "STANDING, AND STILL DRAFTED: Leo" in watch.text() and 7 in watch._attackers  # it fell where it was
    beasts[0]["position"]["x"] = 13
    look(2700)
    assert "squirrel (target 7) at x=13" in watch.text()

    watch._events.append(("pawn_killed", {"pawn": {"id": 7}}))
    watched.update(detailed=[person(1, "Ana", 10, "Sow")], pawns=beasts[1:])
    look(3000)
    assert watch.text() == ""

    vest = {"thing_id": 53, "label": "flak vest (good 90%)", "def_name": "Apparel_FlakVest", "categories": [], "position": {"x": 20, "z": 10}}
    watched["things"] += [vest, {**rifle, "thing_id": 54, "position": {"x": 11, "z": 10}}]
    watched["posts"].clear()
    for wanted in ("Gun_Rifle", 51, "Flak vest"):
        watch.equip({"colonist_id": "1", "weapon": wanted})
    assert [(b["job_def"], b["target_thing_id"]) for _, b in watched["posts"]] == [("Equip", 54), ("Equip", 51), ("Wear", 53)]
    with pytest.raises(ValueError, match="nobody can take Gun_Minigun.*Gun_Rifle 54"):
        watch.equip({"colonist_id": "1", "weapon": "Gun_Minigun"})


def test_a_raid_is_everybody_around_its_leader_but_not_the_animals(watched: dict) -> None:
    def pawn(i: int, kind: str, x: int) -> dict:
        return {"id": i, "thing_id": i, "def_name": kind, "label": f"{kind} {i}", "position": {"x": x, "z": 10},
                "categories": ["Animals"] if kind == "Deer" else []}

    there = [pawn(21, "Human", 50), pawn(22, "Human", 52), pawn(23, "Deer", 51), pawn(24, "Human", 120)]
    watched.update(detailed=[], pawns=there, beasts=there, things=[], inventory={})
    watch._events.append(("letter_received", {"letter": {"label": "Raid", "def": "ThreatBig"}, "targets": {
        "primaryLabel": "Joe", "primaryDefName": "Human", "primaryPos": "(50, 0, 10)"}}))
    watch._look(1000)
    assert set(watch._attackers) == {21, 22} and "Raid (Joe) at x=50,z=10" in watch.happened()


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


def test_alerts_have_someone_in_charge_until_they_are_solved(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace as N

    for name in ("_now", "_solved", "_tick"):
        monkeypatch.setattr(alerts, name, [])

    def state(tick: int, *found: tuple) -> N:
        return N(colony=N(tick=tick), colonists=[N(colonist_id="5", name="Bob", position=(12, 14))], alerts=[
            N(label=label, priority=p, explanation=why, target_ids=ids) for label, p, why, ids in found])

    pen = ("Pen needed", "Medium", "Some of your tame animals\nare roamers.", [3485])
    alerts.survey(state(100, pen, ("Colonist needs rescue", "Critical", "Carry them to a bed.", [5])))
    said = alerts.text()
    assert said.index("[Critical] Colonist needs rescue: Carry them to a bed. It is about Bob at x=12,z=14.") < said.index("Pen needed: Some of your tame animals are roamers.")
    alerts.adopt([{"alert": "Colonists need rescue", "agent": "medical_officer", "doing": "bed for Bob"}, "nonsense",
                  {"alert": "Pen needed", "agent": "nobody"}, {"alert": "", "agent": "medical_officer"}], {"medical_officer"})
    assert "Carry them to a bed." in alerts.task("medical_officer") and "bed for Bob" in alerts.task("medical_officer")
    assert alerts.task("construction_planner") == ""

    alerts.survey(state(100))  # the same turn, thought again
    assert len(alerts._now) == 2
    alerts.survey(state(200, pen, ("2 colonists need rescue", "Critical", "Carry them to a bed.", [5])))
    assert "turn 2 with it] 2 colonists need rescue" in alerts.text() and "You left it to medical_officer: bed for Bob" in alerts.text()
    alerts.survey(state(300, pen))
    assert "ALERTS SOLVED since the last turn: 2 colonists need rescue." in alerts.text() and alerts.task("medical_officer") == ""
    alerts.adopt(None, set())
    last = engine.Tail(sandbox / "harness.jsonl").read()[-1]
    assert last["kind"] == "alerts" and [a["label"] for a in last["solved"]] == ["2 colonists need rescue"] and last["now"][0]["turns"] == 3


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


def test_help_covers_every_command(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = (Path(engine.__file__).parent / "app.py").read_text(encoding="utf-8")
    handled = set(re.findall(r'"(/[a-z]+)"', source[source.index("def command("):])) | {f"/{m}" for m in MODES}
    assert handled == set(help.COMMANDS)  # one that is not explained, or explained and gone
    readme = (Path(engine.__file__).parents[2] / "README.md").read_text(encoding="utf-8")
    assert not [c for c in help.COMMANDS if f"`{c}" not in readme]

    said = "\n".join(x for x, _ in help.lines())
    assert all(c in said for c in help.COMMANDS) and "?question" in said
    assert help.lines("/steer")[0][0].startswith("/steer: steer with one order") and len(help.lines("steer")) == 2
    assert "Shift+Tab chooses" in help.lines("orders")[1][0] and help.lines("games")[0][0] == "GAMES"
    assert help.lines("/games")[0][0].startswith("/games: choose") and "Ctrl+S" in str(help.lines("keys"))
    assert "no help about 'dragons'" in help.lines("dragons")[0][0]

    async def go() -> str:
        app = HarnessApp()
        async with app.run_test(size=(140, 50)) as pilot:
            for s in ("/help watch", "/stear left", "/interval", "/interval 45"):
                app.query_one("#prompt").value = s
                await pilot.press("enter")
            return "\n".join(line.text for line in app.query_one("#log", RichLog).lines)

    text = asyncio.run(go())
    assert "SEEING WHAT HAPPENS" in text and "Did you mean /steer?" in text and "runs 180 s between turns" in text
    assert engine.load_config()["interval"] == 45


def test_the_whole_prompt_of_an_agent_can_be_read(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness.screens import Reader

    monkeypatch.setattr(engine, "RUNS", sandbox / "runs")
    run = engine.RUNS / "20261215-010000"
    run.mkdir(parents=True)
    monkeypatch.setenv("RIMHARNESS_RUN_DIR", str(run))
    monkeypatch.setattr(control, "KEEP", 2)
    for n in (1, 2, 3):
        control._number[0] = n
        control.keep("construction_planner", [{"role": "system", "content": "You are the CONSTRUCTION PLANNER"},
                                              {"role": "user", "content": f"turn {n}: build"}])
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


@pytest.fixture
def zoo(watched: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A colony with Bob, good with animals, and Vivo, who is not; an alpaca, a hare and a tamed donkey."""
    for name, value in (("_tasks", {}), ("_around", {}), ("_ours", {}), ("_handlers", []), ("_facts", {})):
        monkeypatch.setattr(taming, name, value)
    monkeypatch.setattr(watch, "strangers", {})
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


def test_an_animal_is_followed_and_tried_until_it_is_ours(zoo: dict, sandbox: Path) -> None:
    taming._look(zoo["tick"])
    said = taming.text()
    assert "- Alpaca x1: target 50, 28 cells away, wildness 25%, asks for Animals 2; gives WoolAlpaca every 10 days; needs a pen" in said
    assert "Hare" not in said and "OUR ANIMALS: 1 Donkey" in said  # nobody is able to tame a hare
    for who, target, why in ((2, 50, "asks for Animals 2 and Vivo has 1; the best is Bob"), (1, 60, "asks for Animals 8"), (1, 70, "not one"),
                             (1, None, "nothing is not one"), (9, 50, "nobody")):
        with pytest.raises(ValueError, match=why):
            taming.tame({"colonist_id": who, "target": target})
    taming.step()
    assert not zoo["posts"]  # nothing was ordered

    taming.tame({"colonist_id": 1, "target": 50})
    zoo["job"] = "Ingest"
    taming.step()
    assert not zoo["posts"]  # lunch first
    zoo["job"] = "Sow"
    taming.step()
    taming.step()
    assert zoo["posts"] == [{"pawn_id": 1, "job_def": "Follow", "queue": False, "target_thing_id": 50}]
    zoo["at"][1], zoo["refuse"] = (38, 10), True
    taming.step()
    assert taming._tasks[50]["tries"] == 0  # it sleeps: he stays there
    zoo["refuse"] = False
    taming.step()
    assert zoo["posts"][1] == {"initiator_id": 1, "recipient_id": 50, "interaction_def_name": "TameAttempt"}
    assert zoo["posts"][2]["job_def"] == "Goto" and "BEING TAMED: Bob after Alpaca 50, 1 attempts so far." in taming.text()
    zoo["tick"] += taming.AGAIN - 1
    taming.step()
    assert len(zoo["posts"]) == 3  # the game allows one attempt every 12 hours
    zoo["tick"] += 1
    taming.step()
    assert zoo["posts"][3]["job_def"] == "Follow"
    taming.step()
    zoo["faction"] = "PlayerColony"
    taming.step()
    assert not taming._tasks and engine.Tail(sandbox / "harness.jsonl").read()[-1] | {"ts": 0} == {
        "ts": 0, "kind": "tamed", "who": "Bob", "what": "Alpaca", "tries": 2}
    taming.step()
    assert len(zoo["posts"]) == 6


def test_taming_gives_way_to_danger_and_to_what_cannot_be(zoo: dict) -> None:
    taming._look(0)
    taming.tame({"colonist_id": 1, "target": 50})
    watch._attackers[5] = {"name": "squirrel", "down": False}
    taming.step()
    assert not zoo["posts"]
    watch._attackers.clear()
    taming.step()
    zoo["tick"] += taming.TIRED + 1
    taming.step()
    assert [p["job_def"] for p in zoo["posts"]] == ["Follow", "Goto"]  # it cannot be reached: back to work for a while
    del zoo["at"][50]
    taming.step()
    assert not taming._tasks


def test_a_wild_person_is_told_from_a_visitor(zoo: dict) -> None:
    zoo["at"][80] = (200, 10)
    watch._people[0]["skills"]["animals"] = 7
    for name in ("Fizz", "Unknown"):
        watch._events.append(("letter_received", {"letter": {"label": "Somebody comes", "def": "NeutralEvent"}, "ticks": 90_000 if name == "Fizz" else 40_000,
                                                  "targets": {"primaryLabel": f"{name}<color=#999>, Sheriff</color>", "primaryDefName": "Human"}}))
    watch._hear()
    taming._look(zoo["tick"])
    assert "Wild person" not in taming.text()  # nobody wild came
    watch.strangers["Fizz"] = (90_000, "Wild woman wanders in")
    taming._look(zoo["tick"])
    assert "Wild person Fizz" in taming.text()
    watch.strangers["Fizz"] = (90_000, "Llega una salvaje")
    zoo["incidents"] = [{"incident_def": "WildManWandersIn", "days_since_occurred": 10_000 / 60_000}]
    taming._look(zoo["tick"])
    assert "- Wild person Fizz: target 80, 188 cells away, wildness 75%, asks for Animals 7; joins as one more colonist" in taming.text()
    assert sum(a["kind"] == taming.WILD for a in taming._around.values()) == 1
    assert "target" not in taming.text(False) and "resource_manager orders it" in taming.text(False)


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


@pytest.fixture
def jail(watched: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A base whose lot A1 is a closed room with two beds, Vivo and Bob, and the saved game as text."""
    from rimharness import prison

    for name, value in (("_fallen", {}), ("_held", {}), ("_cells", {}), ("_asked", {}), ("_tasks", {}), ("_set", set())):
        monkeypatch.setattr(prison, name, value)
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


def test_prison_beds_are_set_once_and_the_fallen_are_captured(jail: dict, sandbox: Path) -> None:
    from rimharness import prison

    prison._look()
    assert jail["loads"] == [] and prison._fallen.keys() == {40} and prison._held[50]["loyal"]  # nothing to set yet
    said = prison.text()
    assert "- Kopp (target 40) at x=30,z=10" in said and "no free prison bed: furnish" in said
    assert "- Roach (target 50), health 100%, only held: loyal to their own people, will never join" in said
    assert "Best Social: Vivo 9, Bob 3." in said
    with pytest.raises(ValueError, match="no free prison bed: furnish"):
        prison.capture({"colonist_id": 1, "target": 40})

    layout.meant(jail["cells"], "PrisonCell")
    prison._look()
    assert len(jail["loads"]) == 1 and "\t" * 6 + "<forOwnerType>Prisoner</forOwnerType>\n" + "\t" * 5 + "</thing>" in jail["save"]
    prison._look()
    assert len(jail["loads"]) == 1  # the same beds are not set again
    with pytest.raises(ValueError, match="41 is not somebody down who can be captured. There are: Kopp 40"):
        prison.capture({"colonist_id": 1, "target": 41})
    with pytest.raises(ValueError, match="never join: release or keep"):
        prison.prisoner({"target": "roach", "do": "recruit"})

    prison.capture({"colonist_id": 1, "target": "Kopp"})
    prison.step()
    assert jail["posts"][0][1]["job_def"] == "Goto" and "GOING TO CAPTURE: Vivo after Kopp." in prison.text()
    prison.step()
    assert len(jail["posts"]) == 2  # not closer: the order again
    jail["at"][1] = (29, 10)
    prison.step()
    assert jail["posts"][2] == ("faction", {"pawn_id": 40, "make_prisoner": True}) and not prison._tasks
    assert engine.Tail(sandbox / "harness.jsonl").read()[-1]["kind"] == "captured"

    taken = "<interactionMode>MaintainOnly</interactionMode><resistance>12</resistance><recruitable>True</recruitable>"
    jail["save"] = jail["save"].replace(_person(40, down=True), _person(40, guest=taken))
    prison.prisoner({"target": 50, "do": "release"})
    prison._look()
    assert jail["save"].count("<interactionMode>AttemptRecruit<") == 1 and "<interactionMode>Release<" in jail["save"]
    assert "- Kopp (target 40), health 100%, being invited to join: resistance 12.0" in prison.text()

    layout.meant(jail["cells"], "Bedroom")  # the room has another use now
    prison._look()
    assert "forOwnerType" not in jail["save"]


def test_a_room_gets_the_furniture_of_its_kind_where_it_fits(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import places

    world = Ground(monkeypatch)
    sizes = {"FueledStove": "3x1", "ElectricStove": "3x1", "Shelf": "2x1", "Table2x2c": "2x2", "Table1x2c": "1x2"}
    extra = {"ElectricStove": "; power uses 350W", "DiningChair": "; needs Construction 4"}
    monkeypatch.setattr(knowledge, "facts", lambda names: [
        f"{names[0]} [Building]; size {sizes.get(names[0], '1x1')}; cost 20 of stuff (Woody){extra.get(names[0], '')}"])
    watch._people[:] = [{"id": 1, "name": "Vivo", "at": (10, 10), "skills": {"construction": 3}}]
    sent = []
    plain = world.game

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if method == "POST" and "blueprint" in path and body["blueprint"]["buildings"]:
            sent.append(body)
            world.plans |= {(body["position"]["x"] + b["rel_x"], body["position"]["z"] + b["rel_z"]): b["def_name"]
                            for b in body["blueprint"]["buildings"]}
            return {}
        return plain(method, path, timeout, body)

    monkeypatch.setattr(engine, "game", game)
    layout._look((60, 60))
    with pytest.raises(ValueError, match="no kind of room 'Spa'. Kinds: Bedroom"):
        places.furnish({"room": "A1", "as": "Spa"})
    places.furnish({"room": "a1", "as": "kitchen"})
    walls, pieces = sent[0]["blueprint"]["buildings"], sent[1]["blueprint"]["buildings"]
    assert len(walls) == 24 and [p["def_name"] for p in pieces] == ["FueledStove", "Shelf", "TorchLamp"]  # no power: not electric
    stove = pieces[0]
    rect = {n: r for n, r, _ in layout._lots()}["A1"]
    front = places._front((stove["rel_x"], stove["rel_z"]), stove["rotation"])
    assert rect[0] < front[0] < rect[2] and rect[1] < front[1] < rect[3]  # somebody can stand at it
    taken = [c for p in pieces for c in layout.footprint(p["rel_x"], p["rel_z"], layout._size(p["def_name"]), p["rotation"])]
    assert len(taken) == len(set(taken)) == 6 and front not in taken
    layout._look((60, 60))
    assert "FueledStove (ordered, not built), Shelf (ordered, not built)" in layout.text(True)
    assert "WHAT THE ROOMS ARE: Kitchen A1." in places.text(False) and "DiningRoom, eating at a table" in places.text(False)

    places.furnish({"room": "A2", "as": "dining room"})
    table, *seats = sent[-1]["blueprint"]["buildings"][:-1]
    assert table["def_name"] == "Table2x2c" and [s["def_name"] for s in seats] == ["Stool"] * 4  # chairs ask for Construction 4
    around = {n for c in layout.footprint(table["rel_x"], table["rel_z"], (2, 2), table["rotation"]) for n in layout._sides(c)}
    assert all((s["rel_x"], s["rel_z"]) in around for s in seats)
    layout._look((60, 60))
    with pytest.raises(ValueError, match="A2 got nothing new as DiningRoom: it has all its furniture"):
        places.furnish({"room": "A2", "as": "DiningRoom"})



def test_the_time_between_turns_can_change_while_the_game_runs(monkeypatch: pytest.MonkeyPatch, sandbox: Path) -> None:
    monkeypatch.setattr(control, "_last", {})
    assert control.interval(180) == 180
    (sandbox / "control.json").write_text(json.dumps({"interval": 300}), encoding="utf-8")
    assert control.interval(180) == 300
    assert engine.DEFAULTS["interval"] >= 120  # the AI takes minutes to think: the game should run about as long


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
