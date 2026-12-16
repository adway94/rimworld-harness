"""Offline tests of turns: orders, pushes, pauses, the chief, the app without a run."""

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
from helpers import kinds, lead, put, scenario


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


def test_the_chief_sends_only_the_work_that_changes(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    answer = json.dumps({"priorities": ["wood"], "tasks": {"resource_manager": "Cut 10 trees", "quest_runner": None}, "work": {
        "bob": {"PlantCutting": 1, "Hauling": 3}, "8": {"Cooking": 1}, "Nobody": {"Mining": 1}}})
    crew, state = lead(monkeypatch, answer, {"7": {"PlantCutting": 3, "Hauling": 3}, "8": {"Cooking": 1}})
    plan = asyncio.run(chief.review(crew, state))
    assert [(a.target_colonist_id, a.parameters) for a in plan.actions] == [("7", {"PlantCutting": 1})]
    assert all(a.ALLOWED_ACTIONS == {"craft", "no_action"} for a in crew._role_agents)
    asked = crew.asked[0]  # RIMAPI 2.0 lists only the work that is on: the rest is off, not something they can't do
    assert "Bob: skills Plants 8. On, 3: PlantCutting, Hauling. Off: Firefighter, Patient, Doctor," in asked
    assert "Ana: skills none. On, 1: Cooking. Off:" in asked and "Can't do:" not in asked
    newer = chief._describe_work(state, {"8": {"Cooking": 1, "Doctor": 0, "Mining": -1}})  # a newer mod says who can't
    assert "Off: Firefighter, Patient, Doctor," in newer and newer.endswith("Can't do: Mining.")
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


def test_help_covers_every_command(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = (Path(engine.__file__).parent / "app_input.py").read_text(encoding="utf-8")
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


def test_the_time_between_turns_can_change_while_the_game_runs(monkeypatch: pytest.MonkeyPatch, sandbox: Path) -> None:
    monkeypatch.setattr(control, "_last", {})
    assert control.interval(180) == 180
    (sandbox / "control.json").write_text(json.dumps({"interval": 300}), encoding="utf-8")
    assert control.interval(180) == 300
    assert engine.DEFAULTS["interval"] >= 120  # the AI takes minutes to think: the game should run about as long


def test_wounds_nobody_tends_reach_the_chief_and_the_medic(monkeypatch: pytest.MonkeyPatch) -> None:
    detailed = [
        {"colonist": {"id": 7, "name": "Bob"}, "colonist_work_info": {"work_priorities": [{"work_type": "Cooking", "priority": 1}]},
         "colonist_medical_info": {"is_downed": False, "hediffs": [{"tendable_now": True, "is_tended": False}]}},
        {"colonist": {"id": 8, "name": "Ana"}, "colonist_work_info": {"work_priorities": [{"work_type": "Hauling", "priority": 3}]},
         "colonist_medical_info": {"is_downed": True, "hediffs": [{"tendable_now": True, "is_tended": False},
                                                                  {"tendable_now": True, "is_tended": True}]}},
        {"colonist": {"id": 9, "name": "Kim"}, "colonist_work_info": {"work_priorities": [
            {"work_type": "Doctor", "priority": 0, "is_totally_disabled": True}]}, "colonist_medical_info": {"hediffs": []}}]
    monkeypatch.setattr(engine, "game", lambda *a, **k: detailed)
    now = chief._work_now()
    chief._skills.update({"7": {"Medicine": 2}, "8": {"Medicine": 9}, "9": {"Medicine": 6}})
    said = chief.care(now)
    assert said.startswith("WOUNDS NOBODY TENDED: Bob 1, Ana 1 (down). Nobody up has Doctor on")
    assert said.endswith("Doctor is off for Bob (Medicine 2).")  # Ana is down, Kim can never do it
    chief._last_work.update(now)
    assert said in prompts.extend("medical_officer") and "tell it with to_chief" in prompts.extend("medical_officer")
    assert "WOUNDS" not in prompts.extend("construction_planner")
    detailed[0]["colonist_work_info"]["work_priorities"].append({"work_type": "Doctor", "priority": 2})
    assert chief.care(chief._work_now()).endswith("Doctor is on for Bob (Medicine 2, priority 2).")
    detailed[0]["colonist_medical_info"]["hediffs"].clear()
    detailed[1]["colonist_medical_info"]["hediffs"].clear()
    assert chief.care(chief._work_now()) == ""


def test_short_food_shows_who_works_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    detailed = [
        {"colonist": {"id": 7, "name": "Bob"}, "colonist_work_info": {"work_priorities": [
            {"work_type": "Cooking", "priority": 2}, {"work_type": "Hunting", "priority": 0}, {"work_type": "Growing", "priority": 0}]},
         "colonist_medical_info": {"hediffs": []}},
        {"colonist": {"id": 8, "name": "Ana"}, "colonist_work_info": {"work_priorities": [
            {"work_type": "Hunting", "priority": 0}, {"work_type": "Growing", "priority": 1}]},
         "colonist_medical_info": {"is_downed": True, "hediffs": []}}]
    monkeypatch.setattr(engine, "game", lambda *a, **k: detailed)
    chief._last_work.update(chief._work_now())
    chief._skills.update({"7": {"Shooting": 6, "Plants": 2, "Cooking": 4}, "8": {"Shooting": 9, "Plants": 8}})
    chief._food["days"] = 2.0
    said = chief.food()
    assert said.startswith("FOOD IS SHORT: 2.0 days left, 0 meals ready, 0 raw food near the base.")
    assert "- Hunting: on for nobody; off for Bob (Shooting 6)." in said  # Ana is down
    assert "- Growing: on for nobody; off for Bob (Plants 2)." in said and "Fishing" not in said
    assert "- Cooking: on for Bob (Cooking 4, priority 2)." in said and said.endswith("Cooking has nothing to cook.")
    team = [agents.Agent("resource_manager", actions=frozenset({"growing_zone"})), agents.Agent("defense_commander", actions=frozenset({"attack"}))]
    monkeypatch.setattr(agents, "load", lambda: team)
    assert said in prompts.extend("resource_manager") and "WOUNDS" not in prompts.extend("resource_manager")
    assert "FOOD IS SHORT" not in prompts.extend("defense_commander")
    detailed[0]["colonist_medical_info"]["hediffs"].append({"tendable_now": True, "is_tended": False})
    assert "- Cooking: on for Bob (Cooking 4, wounded, priority 2)." in chief.food(chief._work_now())
    stock._have.update({"MealSimple": 20, "RawRice": 50})
    chief._food["days"] = 6.0
    assert chief.food() == ""


def test_requests_stay_open_until_the_chief_closes_them(sandbox: Path) -> None:
    from rimharness import requests
    (sandbox / "run.json").write_text(json.dumps({"game": "Old", "save": "Old"}), encoding="utf-8")
    requests.turn(60000)
    chief.listen("construction_planner", {"requests": [{"what": "a stonecutter's table", "why": "stone walls instead of steel"}]})
    chief.listen("resource_manager", {"requests": ["A stonecutters table", {"what": "a butcher table"}, {"what": ""}]})
    said = requests.text()
    assert "- #1 construction_planner, resource_manager, since day 2: a stonecutter's table (why: stone walls instead of steel)" in said
    assert "- #2 resource_manager, since day 2: a butcher table" in said and "#3" not in said  # alike asks are one
    assert "YOUR REQUESTS TO THE CHIEF" in prompts.extend("construction_planner") and '"requests": [{"what"' in prompts.extend("construction_planner")
    requests.turn(120000)
    requests.answer([{"id": 1, "status": "keep", "answer": "after the freezer"}, {"id": 2, "status": "refused", "answer": "no meat"}, "x"])
    said = requests.text()
    assert "#1" in said and "You said on day 3: after the freezer" in said and "#2" not in said
    assert "- #2 a butcher table: refused, the chief said: no meat" in requests.for_agent("resource_manager")
    requests.turn(100000)  # loaded back before the answers: they did not happen
    assert "#2 resource_manager" in requests.text() and "You said" not in requests.text()
    requests.turn(60000 + requests.EXPIRE + 1)  # nobody asked again nor answered
    assert requests.text() == "" and "lapsed" in requests.for_agent("resource_manager")
    (sandbox / "run.json").write_text(json.dumps({"game": "Old", "save": "Copy"}), encoding="utf-8")
    assert "lapsed" in requests.for_agent("resource_manager")  # a copy carries on its game's requests


def test_each_agent_sees_the_workbenches_its_work_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import requests
    monkeypatch.setattr(knowledge, "benches", lambda: [
        ("FueledStove", "FueledStove [Building]; cost Steel 80; makes MealSimple"),
        ("TableButcher", "TableButcher [Building]; cost WoodLog 20; makes ButcherCorpseFlesh, Kibble"),
        ("FueledSmithy", "FueledSmithy [Building]; cost Steel 100; requires research Smithing; makes MeleeWeapon_Club, Mech_Lancer"),
        ("TableStonecutter", "TableStonecutter [Building]; cost Steel 30; requires research Stonecutting; makes BlocksGranite")])
    monkeypatch.setattr(knowledge, "kinds", lambda defs: {
        "MealSimple": ("Item", "nutrition 0.9"), "Kibble": ("Item", "nutrition 0.05"), "MeleeWeapon_Club": ("Weapon", ""),
        "Mech_Lancer": ("Weapon", ""), "BlocksGranite": ("Item", "")})
    stock._benches[:] = ["- FueledStove: makes MealSimple. Orders now: NONE"]
    layout._researched[:] = [{"Stonecutting"}]
    food = requests.benches("resource_manager")
    assert "- FueledStove: BUILT. makes MealSimple" in food
    assert "- TableButcher: makes ButcherCorpseFlesh, Kibble; cost WoodLog 20; can be built now" in food
    assert requests.benches("defense_commander").endswith(
        "- FueledSmithy: makes MeleeWeapon_Club; cost Steel 100; needs research Smithing first")
    assert "TableStonecutter: makes BlocksGranite; cost Steel 30; can be built now" in requests.benches("construction_planner")
    assert requests.benches("medical_officer") == "" and requests.benches("map_analyst") == ""


def test_trends_come_from_the_games_own_history(sandbox: Path) -> None:
    from rimharness import ledger
    (sandbox / "run.json").write_text(json.dumps({"game": "Old", "save": "Old"}), encoding="utf-8")
    assert ledger.trend("meals") == "No turns of this game are kept yet." and ledger.trends() == ""
    p = ledger.path("Old")
    p.parent.mkdir(parents=True)
    turns = [{"tick": 60000 * d, "date": f"{d}th of Aprimay, 5500, 9h", "colony": {"food_days": 6 - 2 * d, "wealth": 1000},
              "stock": {"near": {"MealSimple": 30 - 10 * d, "RawRice": 5, "Steel": 100}, "far": {"Steel": 50}}} for d in range(3)]
    p.write_text("".join(json.dumps(x) + "\n" for x in turns), encoding="utf-8")
    assert ledger.trend("meals") == ("meals over the last 2.0 days: Aprimay 0, 9h: 30, Aprimay 1, 9h: 20, Aprimay 2, 9h: 10. "
                                     "Change: -10.0 a day; at that pace it runs out in about 1.0 days.")
    assert ledger.trend("steel") == "steel: steady at 150 over the last 2.0 days."
    assert ledger.trend("food_days").endswith("Change: -2.0 a day.")  # days of food are not counted down twice
    assert ledger.trend("Plasteel").startswith("Nothing called 'Plasteel'")
    said = ledger.trends()
    assert said.startswith("TRENDS") and "- raw food: steady at 5" in said
    assert "TRENDS" in prompts.extend("resource_manager") and "TRENDS" not in prompts.extend("defense_commander")
    from rimharness import tools
    assert "trend" in tools.text("resource_manager")


def test_the_work_check_sets_the_grid_against_the_needs(monkeypatch: pytest.MonkeyPatch, sandbox: Path) -> None:
    from rimharness import requests, tools
    detailed = [
        {"colonist": {"id": 7, "name": "Bob"}, "colonist_work_info": {"work_priorities": [
            {"work_type": "Doctor", "priority": 0}, {"work_type": "Cooking", "priority": 2}, {"work_type": "Hauling", "priority": 3}]},
         "colonist_medical_info": {"hediffs": []}},
        {"colonist": {"id": 8, "name": "Ana"}, "colonist_work_info": {"work_priorities": [
            {"work_type": "Doctor", "priority": 0}, {"work_type": "Cooking", "priority": 0}],
            "skills": [{"name": "Cooking", "level": 1, "passion": 2}, {"name": "Medicine", "level": 9, "passion": 0}]},
         "colonist_medical_info": {"hediffs": [{"tendable_now": True, "is_tended": False}]}}]
    monkeypatch.setattr(engine, "game", lambda *a, **k: detailed)
    chief._last_work.update(chief._work_now())
    chief._skills.update({"7": {"Medicine": 2, "Cooking": 5}, "8": {"Medicine": 9, "Cooking": 1}})
    chief._food["days"] = 10.0
    stock._have.update({"MealSimple": 30})
    (sandbox / "run.json").write_text(json.dumps({"game": "Old", "save": "Old"}), encoding="utf-8")
    chief.listen("medical_officer", {"requests": [{"what": "Doctor on for Ana", "why": "she has Medicine 9"}]})
    said = tools.answer("work_check", "{}").splitlines()
    assert said[1] == ("- Doctor: on for NOBODY; best off: Ana (Medicine 9). NEED: WOUNDS NOBODY TENDED: Ana 1. "
                       "Asked in #1 medical_officer.")
    assert said[2] == ("- Cooking: on for Bob (Cooking 5, priority 2); best off: Ana (Cooking 1); learns it fastest: Ana "
                       "(burning passion, Cooking 1).")
    assert "a burning passion at 150%" in said[0]
    assert said[3] == "- Hauling: on for Bob (priority 3)."
    assert "work_check" in tools.text("colony_chief")


def test_a_newer_mod_lists_the_plans_the_game_has(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace
    plans = [{"id": 50 + i, "builds": "TableStonecutter", "stage": "blueprint", "position": {"x": 130 + i, "z": 116},
              "materials_needed": [{"def_name": "Steel", "count": 105}]} for i in range(5)]
    plans.append({"builds": "Wall", "stage": "frame", "position": {"x": 1, "z": 2}, "materials_needed": [{"def_name": "Steel", "count": 0}]})
    plans.append({"builds": "Wall", "stage": "blueprint", "position": {"x": 1, "z": 3}, "materials_needed": [{"def_name": "WoodLog", "count": 5}]})
    monkeypatch.setattr(engine, "_routes", {supply.PLANNED})
    monkeypatch.setattr(engine, "game", lambda *a, **k: plans if supply.PLANNED in a[1] else [])
    monkeypatch.setattr(stock, "_have", Counter({"Steel": 300}))
    monkeypatch.setattr(stock, "_ask", lambda *a, **k: [])  # no workbench: nothing reaches the real game
    asyncio.run(supply.survey(SimpleNamespace(map=SimpleNamespace(terrain=SimpleNamespace(colony_center=(130, 120))))))
    assert supply.bill() == Counter({"Steel": 525, "WoodLog": 5})
    said = supply.text()
    assert ("- TableStonecutter x5 (5 blueprint) at x=130,z=116 (id 50); x=131,z=116 (id 51); x=132,z=116 (id 52); "
            "x=133,z=116 (id 53) .... "
            "The same thing planned 5 times: one may be enough") in said
    assert "- Wall x2 (1 frame, 1 blueprint) at x=1,z=2; x=1,z=3" in said and "Wall x2 (1 frame, 1 blueprint) at x=1,z=2; x=1,z=3." not in said
    assert "- Steel: 300 of 525" in said
    posted: list = []
    monkeypatch.setattr(engine, "game", lambda *a, **k: posted.append(a))
    monkeypatch.setattr(engine, "_routes", {supply.PLANNED, supply.CANCEL})
    before = list(supply._planned)
    supply._planned[:] = [{"id": 3, "builds": "TableStonecutter", "position": {"x": 130, "z": 116}, "rotation": 0}]
    cells = layout.footprint(130, 116, layout._size("TableStonecutter"), 0)
    layout._plans.update(dict.fromkeys(cells, "TableStonecutter"))
    supply.cancel({"ids": [3, "4"]})
    assert posted == [("POST", supply.CANCEL, 10, {"map_id": 0, "ids": [3, 4]})] and "cancel_plan" not in said
    assert not supply._planned and not any(c in layout._plans for c in cells)  # a new one may go there in the same turn
    supply._planned[:] = before
    with pytest.raises(ValueError, match='needs "ids"'):
        supply.cancel({"ids": ["the extra table"]})
    assert "cancel_plan with their ids" in supply.text()
    monkeypatch.setattr(engine, "_routes", {"-"})
    with pytest.raises(ValueError, match="cannot cancel single plans"):
        supply.cancel({"ids": [3]})


def test_the_calendar_says_when_the_growing_season_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import ledger
    temps = [8, 14, 20, 26, 28, 24, 16, 9, 3, -5, -12, -2]  # Aprimay 1-5 first
    quadrums = ["Aprimay", "Jugust", "Septober", "Decembary"]
    climate = {"quadrum": "Septober", "day": 7, "season": "fall", "outdoor_temperature": 11.2, "twelfth": "Eighth",
               "twelfths": [{"twelfth": n, "quadrum": quadrums[i // 3], "days": f"{i % 3 * 5 + 1}-{i % 3 * 5 + 5}",
                             "average_temperature": temps[i], "growing": 6 <= temps[i] <= 42}
                            for i, n in enumerate(["First", "Second", "Third", "Fourth", "Fifth", "Sixth", "Seventh", "Eighth",
                                                   "Ninth", "Tenth", "Eleventh", "Twelfth"])]}
    monkeypatch.setattr(engine, "_routes", {ledger.CLIMATE})
    monkeypatch.setattr(engine, "game", lambda *a, **k: climate)
    ledger.write(None, None)  # no game chosen: nothing is written, the climate is read all the same
    assert ledger.calendar() == ("CALENDAR: today Septober 7, fall, 11 C outdoors. Crops grow now; the growing season ends in "
                                 "4 days, when Septober 11-15 averages 3 C. Coldest: Decembary 6-10, -12 C on average; "
                                 "hottest: Jugust 6-10, 28 C.")
    climate["twelfth"], climate["day"] = "Eleventh", 6
    ledger.write(None, None)
    assert "Crops do not grow now (-12 C on average); they grow again in 10 days, from Aprimay 1-5." in ledger.calendar()
    assert "CALENDAR" in prompts.extend("resource_manager") and "CALENDAR" not in prompts.extend("defense_commander")
    monkeypatch.setattr(engine, "_routes", {ledger.THREAT})
    monkeypatch.setattr(engine, "game", lambda *a, **k: {"threat_points": 35.5, "wealth_total": 13462})
    ledger.write(None, None)
    assert ledger.raids().startswith("RAID SIZE: a raid now would have about 36 points")  # no game chosen: no history


def test_defense_sees_how_big_a_raid_would_be(monkeypatch: pytest.MonkeyPatch, sandbox: Path) -> None:
    from rimharness import ledger
    (sandbox / "run.json").write_text(json.dumps({"game": "Old", "save": "Old"}), encoding="utf-8")
    threat = {"threat_points": 412.5, "wealth_total": 12171.8, "wealth_items": 6420, "wealth_buildings": 3900, "wealth_pawns": 1851}
    monkeypatch.setattr(engine, "_routes", {ledger.THREAT})
    monkeypatch.setattr(engine, "game", lambda *a, **k: threat)
    for tick in (0, 60000):
        ledger.write(SimpleNamespace(model_dump=lambda **k: {"colony": {"wealth": 10000 + tick / 30}}, colony=SimpleNamespace(tick=tick)), None)
    said = ledger.raids()
    assert said.startswith("RAID SIZE: a raid now would have about 412 points") and "buildings 3900" in said
    assert "wealth over the last 1.0 days" in said and "Change: +2000.0 a day" in said
    assert ledger.trend("threat") == "threat: steady at 412.5 over the last 1.0 days."
    assert said in prompts.extend("defense_commander") and "RAID SIZE" not in prompts.extend("resource_manager")


def test_every_agent_sees_what_the_team_ordered_last_turn_and_who() -> None:
    bench = SimpleNamespace(action_type="blueprint", target_colonist_id=None, parameters={"def_name": "TableStonecutter", "x": 130, "z": 116})
    work = SimpleNamespace(action_type="work_priority", target_colonist_id="215", parameters={"Mining": 2})
    step = SimpleNamespace(proposals=[SimpleNamespace(role="construction_planner", summary="stone", actions=[bench]),
                                      SimpleNamespace(role="colony_chief", summary="work", actions=[work])])
    taken = [SimpleNamespace(success=True, error="", **vars(a)) for a in (bench, work)]
    refused = SimpleNamespace(action_type="stockpile_zone", target_colonist_id=None, parameters={"x1": 1, "z1": 2}, success=False, error="No valid cells")
    goals.remember(step, SimpleNamespace(outcomes=[*taken, refused]))
    said = goals.ordered("resource_manager")
    assert said.splitlines()[1:] == ["- construction_planner: blueprint TableStonecutter at x=130,z=116",
                                     "- colony_chief: work_priority for colonist 215"]
    assert said in prompts.extend("resource_manager") and said not in prompts.extend("map_analyst")
    assert "- order blueprint TableStonecutter by construction_planner: sent" in goals.last_turn()


def test_resources_see_what_goes_bad_where_it_lies() -> None:
    things = [{"thing_id": 1, "def_name": "WoodLog", "stack_count": 75, "position": {"x": 12, "z": 10}, "hit_points": 100,
               "deterioration_per_day": 2.0, "roofed": False},
              {"thing_id": 2, "def_name": "WoodLog", "stack_count": 20, "position": {"x": 40, "z": 10}, "hit_points": 60,
               "deterioration_per_day": 2.0, "roofed": False},
              {"thing_id": 3, "def_name": "RawPotatoes", "stack_count": 565, "position": {"x": 11, "z": 10}, "hit_points": 50,
               "rot_days_left": 3.25, "roofed": True},
              {"thing_id": 4, "def_name": "Corpse_Hare", "stack_count": 1, "position": {"x": 9, "z": 10}, "rot_days_left": 0,
               "deterioration_per_day": 1.0, "hit_points": 80},
              {"thing_id": 5, "def_name": "Steel", "stack_count": 300, "position": {"x": 10, "z": 10}, "roofed": True},
              {"thing_id": 6, "def_name": "ChunkGranite", "position": {"x": 10, "z": 10}, "deterioration_per_day": 1.0, "hit_points": 300}]
    assert stock._spoiling_lines(things, (10, 10))[1:] == [
        "- Corpse_Hare x1, at 9,10: rotting now",
        "- RawPotatoes x565, at 11,10: starts to rot in 3.2 days",
        "- WoodLog x95, at 12,10 and 1 more places: worn away in 30 days"]
    assert stock._spoiling_lines([{"def_name": "Steel", "position": {"x": 1, "z": 1}}], None) == []  # an older mod says nothing


def test_the_team_sees_the_fields_and_stockpiles_there_are(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import sites
    zones = [{"id": 1, "type": "Zone_Growing", "label": "Growing zone 1", "cells_count": 58,
              "min": {"x": 10, "z": 10}, "max": {"x": 17, "z": 17}},
             {"id": 3, "type": "Zone_Growing", "label": "Growing zone 2", "cells_count": 25},
             {"id": 0, "type": "Zone_Stockpile", "label": "Storage", "cells_count": 25, "roofed_cells": 25,
              "min": {"x": 30, "z": 30}, "max": {"x": 34, "z": 34}}]
    fields = {1: {"plant_def_name": "Plant_Rice", "plant_count": 35, "expected_yield": 200, "growth_progress": 0.8},
              3: {"plant_def_name": "Plant_Rice", "plant_count": 25, "expected_yield": 100, "growth_progress": 0.4}}
    calls: list = []

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        calls.append((method, path, body))
        if path.startswith("/api/v1/map/zones"):
            return {"zones": zones}
        if "zone/growing" in path:
            return fields[int(path.rsplit("=", 1)[1])]
        return None

    monkeypatch.setattr(engine, "game", game)
    monkeypatch.setattr(knowledge, "facts", lambda defs: {"Plant_Rice": ["Plant_Rice [Plant]; gives RawRice; nutrition 0.175"],
                                                         "RawRice": ["RawRice [Item]; hp 60, nutrition 0.05, value 1.1"]}.get(defs[0], []))
    chief._care[:] = [{"id": "7", "name": "Bob", "down": False, "open": 0}]
    chief._last_work.update({"7": {"Growing": 2}})
    said = sites._fields(2)
    assert said[0] == ("FIELDS NOW (2 growing zones, the game's counts): Plant_Rice: 2 fields, 83 cells, 60 plants, 60% grown on "
                       "average, harvest about 300 RawRice (id 1, 58 cells at x=10..17,z=10..17, id 3, 25 cells). All of it is about "
                       "15 nutrition when harvested; 2 colonists eat about 3.2 a day, so it feeds them about 5 days. Every field is "
                       "sown and harvested by somebody on Growing: Bob.")
    assert said[1].startswith("STOCKPILES NOW (1 zones, 25 cells): Storage id 0, 25 cells at x=30..34,z=30..34, 25 roofed.")
    monkeypatch.setattr(engine, "_routes", {"-"})  # RIMAPI 2.0 takes away stockpiles only
    sites.remove_zone({"zone": "Storage"})
    assert calls[-1] == ("DELETE", "/api/v1/map/zone/stockpile/delete?zone_id=0", None)
    with pytest.raises(ValueError, match="only stockpiles"):
        sites.remove_zone({"zone": 3})
    monkeypatch.setattr(engine, "_routes", {sites.REMOVE})
    sites.remove_zone({"zone": 3})
    assert calls[-1] == ("POST", sites.REMOVE, {"map_id": 0, "zone_id": 3})
    with pytest.raises(ValueError, match="needs \"zone\""):
        sites.remove_zone({"zone": "the big farm"})
