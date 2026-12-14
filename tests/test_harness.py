"""Offline tests: no game, no model server."""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.text import Text
from textual.widgets import Static

from rimharness import agents, control, engine, games, goals, knowledge, models, prompts, quests
from rimharness.app import HarnessApp, Picker, model_rows


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("RIMHARNESS_RUN_DIR", str(tmp_path))
    monkeypatch.setattr(goals, "GOAL", tmp_path / "goal.txt")
    monkeypatch.setattr(agents, "FOLDER", tmp_path / "agents")
    monkeypatch.setattr(games, "SAVES", tmp_path / "saves")
    monkeypatch.setattr(games, "INDEX", tmp_path / "games.json")
    monkeypatch.setattr(games, "BACKUPS", tmp_path / "backups")
    goals._plan.update(goal="", status="active", steps=[], note="", tick=None)
    goals._last_turn.clear()
    goals._failed.clear()
    monkeypatch.setattr(engine, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(models, "FILE", tmp_path / "models.toml")
    monkeypatch.setattr(engine, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(engine, "GAME", "http://127.0.0.1:9")
    monkeypatch.setattr(control, "_push", 0)
    monkeypatch.setattr(control, "_last", {})
    monkeypatch.setattr(control, "_hurry", False)
    control._started.clear()
    control._taken.clear()
    control._active.clear()
    prompts._questions.clear()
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
def test_knowledge_and_prompt(sandbox: Path) -> None:
    assert knowledge.search("camas")[0].startswith("Bed ")
    assert knowledge.search("butcher table")[0].startswith("TableButcher ")
    goals.write_goal("a wooden cabin")
    put(sandbox, 0, False, (1, "build 3 beds"))
    control._take(control._new())
    prompts.receive("medical_officer", {"questions": ["hospital bed", 3, "", "x", "y"]})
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
    goals.write_goal("a stone castle")  # the player changed it while the planner was thinking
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
