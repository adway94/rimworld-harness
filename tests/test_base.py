"""Offline tests of the base: sites, lots, doors, furniture, stock and what buildings need."""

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
from helpers import Bench, Ground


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
              thing("MealSurvivalPack", 9, 51), thing("RawRice", 900, 50), thing("Meat_Hare", 20, 52), thing("WoodLog", 5, 50, is_forbidden=True), thing("Plant_Grass", 1, 50)]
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
    assert "raw food to cook (eaten raw it upsets them): 920 (RawRice 900, Meat_Hare 20)" in said
    assert "WORKBENCHES" not in said and "none built yet" in stock.text(True)

    def down(*a: object) -> None:
        raise ValueError("the game is not answering")

    monkeypatch.setattr(stock, "_ask", down)
    assert asyncio.run(stock.survey(state)) is state and stock.text(False) == ""


def test_lots_share_walls_and_keep_their_doors(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    lots = {n: (r, d) for n, r, d in layout._lots()}
    assert layout.free_lots() == ["A1", "A2", "A3", "A4", "A5", "A6"]
    first, second = world.order(lot="A1"), world.order(lot="a2")
    assert (len(first), len(second)) == (40, 31) and first[lots["A1"][1]] == second[lots["A2"][1]] == "Door"  # big: 11x7 inside
    assert [layout.big(lots[n][0]) for n in layout.free_lots()] == [False] * 4 and lots["A3"][0][2] - lots["A3"][0][0] == layout.STEP
    with pytest.raises(ValueError, match="nothing to add"):
        layout.room({"lot": "A1"})
    with pytest.raises(ValueError, match="no lot Z9. Lots: A1"):
        layout.room({"lot": "Z9"})

    layout._look((60, 60))  # next turn, or the next run: the orders are remembered and the lots do not move
    assert {n: (r, d) for n, r, d in layout._lots() if n[0] == "A"} == lots and "A1" not in layout.free_lots()
    assert "B1" in layout.free_lots()  # both big lots taken: the street goes on with another block
    said = layout.text(True)
    assert "- A1 (inside" in said and "walls or doors still to build: 40" in said and "PROBLEMS" not in said
    assert "- A3: small, inside" in said and "- A3: small, inside x=" in said
    assert "DRAWING" not in layout.text(False)
    world.plans.clear()  # the player took the plans away, or loaded an older save
    layout._look((60, 60))
    assert "A1" in layout.free_lots()

    for lot in ("A1", "A2", "A3", "A4", "A5"):
        world.order(lot=lot)
    world.build()
    layout._look((60, 60))
    assert len(layout._blocks) == 2 and "B1" in layout.free_lots() and not layout._seen["problems"]
    a, b = layout._blocks
    assert (b[0], b[1]) == (a[0] + 4 * layout.STEP, a[1])  # the street goes on: same hall, the end wall shared
    assert len(layout.reserved()) == 2 * 25 * 18 - 18
    assert "- B1: big, inside" in layout.text(True) and "next to A2 (a room for nothing yet)" in layout.text(True)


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

    # a stove is used from the cell south of it: against the south wall nobody could cook at it, as happened in a game
    monkeypatch.setattr(knowledge, "facts", lambda names: ["FueledStove [Building]; size 3x1; used from the cell at offset (x 0, z -1)"]
                        if names == ["FueledStove"] else [])
    with pytest.raises(ValueError, match=r"used from x=54,z=50, where Wall is.*With rotation 2 \(its user stands north of it\) that cell is free"):
        layout.building({"def_name": "FueledStove", "x": 54, "z": 51})
    turned = {"def_name": "FueledStove", "x": 54, "z": 51, "rotation": 180}  # in degrees, as the model wrote it in a game
    layout.building(turned)
    assert turned["rotation"] == 2
    assert layout.user_cell((54, 51), "FueledStove", 1) == (53, 51) and layout.user_cell((54, 51), "FueledStove", 3) == (55, 51)
    monkeypatch.setattr(knowledge, "facts", lambda names: {
        "FueledStove": ["FueledStove [Building]; size 3x1; walked through, not stood on; used from the cell at offset (x 0, z -1)"],
        "Table1x2c": ["Table1x2c [Building]; size 1x2; walked through, not stood on"]}.get(names[0], []))
    layout._offsets.clear()
    world.stands.append(("Table1x2c", 52, 53))  # a table where the cook would stand: the game refuses that too
    layout._look((60, 60))
    with pytest.raises(ValueError, match=r"used from x=52,z=53, where Table1x2c is"):
        layout.building({"def_name": "FueledStove", "x": 52, "z": 54})
    world.stands.append(("FueledStove", 54, 55))  # one built against the north wall, turned to it
    world.rotations[("FueledStove", 54, 55)] = 2
    layout._look((60, 60))
    assert any("FueledStove at x=54,z=55 cannot be used: whoever uses it stands at x=54,z=56, where Wall is" in p for p in layout.problems())


def test_footprints_match_the_game() -> None:
    assert layout.footprint(10, 10, (1, 2)) == [(10, 10), (10, 11)]
    assert layout.footprint(10, 10, (1, 2), 1) == [(10, 10), (11, 10)]
    assert layout.footprint(10, 10, (1, 2), 2) == [(10, 9), (10, 10)]
    assert layout.footprint(10, 10, (3, 2))[0] == (9, 10) and len(layout.footprint(10, 10, (3, 2))) == 6


def test_demolishing_keeps_what_others_need(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    world.order(lot="A3")
    world.order(lot="A4")
    world.build()
    planned = world.order(lot="A6")
    lots = {n: r for n, r, _ in layout._lots()}
    world.extra[next(iter(planned))] = "Human"  # somebody walks over one of the plans
    world.stands += [("Campfire", lots["A4"][0] + 2, lots["A4"][1] + 2)]
    layout._look((60, 60))
    said = layout.text(True)
    assert "KEEP: the only place to cook" in said and "A6 (inside" in said and "Not started: demolish cancels it" in said

    layout.demolish({"room": "a3"})
    gone = {(x, z) for what, x, z in world.removed if what == "designate"}
    assert len(gone) == 17 and not gone & set(layout._edge(lots["A4"]))  # the shared wall stays
    world.removed.clear()
    layout.demolish({"room": "A6"})
    assert len(world.removed) == 23 and {w for w, _, _ in world.removed} == {"destroy"}  # never on top of a person
    assert next(iter(planned)) not in {(x, z) for _, x, z in world.removed}
    with pytest.raises(ValueError, match="no room X1. Rooms: A4"):
        layout.demolish({"room": "X1"})


def test_neighbors_that_go_leave_no_wall_behind_and_no_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    for lot in ("A3", "A4", "A5"):
        world.order(lot=lot)
    world.build()
    layout._look((60, 60))
    lots = {n: set(layout._edge(r)) for n, r, _ in layout._lots()}
    layout.demolish({"room": "A3"})
    layout._look((60, 60))  # the next turn its walls still stand, and nobody took them down yet
    assert "COMING DOWN: 17 walls" in layout.text(True) and "A3 (inside" not in layout.text(True)
    layout.demolish({"room": "A4"})
    gone = {(x, z) for _, x, z in world.removed}
    assert gone == (lots["A3"] | lots["A4"]) - lots["A5"]  # the wall they shared goes too, the one of A5 stays

    world.removed.clear()
    with pytest.raises(ValueError, match="nothing to add"):  # its walls only lose the mark: no need to build them again
        layout.room({"lot": "A4"})
    stay = {(x, z) for _, x, z in world.removed}
    assert stay == lots["A4"] - lots["A5"] and not layout._leaving & lots["A4"]
    layout._look((60, 60))
    assert "A4 (inside" in layout.text(True) and "A5 (inside" in layout.text(True)
    world.stands = [s for s in world.stands if s[1:] not in gone - stay]
    layout._look((60, 60))
    assert not layout._leaving and "COMING DOWN" not in layout.text(True) and "LOOSE" not in layout.text(True)

    layout.marked({"type": "Deconstruct", "x1": 0, "z1": 0, "x2": 119, "z2": 119})  # an agent's own order counts too
    assert layout._leaving == lots["A4"] | lots["A5"]
    layout.marked({"type": "remove-all", "x1": 0, "z1": 0, "x2": 119, "z2": 119})
    world.stands += [("Wall", 62, z) for z in range(58, 61)]
    layout._look((60, 60))
    assert not layout._leaving and "get material back: x1=62,z1=58,x2=62,z2=60." in layout.text(True)


def test_a_plan_that_could_not_be_erased_goes_later(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    planned = world.order(lot="A3")
    busy, built = sorted(planned)[:2]
    world.extra |= {busy: "WoodLog", built: "Human"}
    layout._look((60, 60))
    layout.demolish({"room": "A3"})
    assert len(world.removed) == 22 and layout._unwanted == {busy, built}
    world.plans = {busy: "Wall"}
    world.stands = [("Wall", *built)]
    world.extra, world.removed = {}, []
    layout._look((60, 60))
    assert sorted(world.removed) == [("designate", *built), ("destroy", *busy)] and not layout._unwanted
    assert layout._leaving == {built} and not layout._plans and "A3 (inside" not in layout.text(True)


def test_floors_come_last(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Ground(monkeypatch)
    layout._look((60, 60))
    world.order(lot="A3")
    layout._look((60, 60))
    world.build()
    inside = {n: (r[0] + 3, r[1] + 3) for n, r, _ in layout._lots()}["A3"]
    world.stands.append(("TorchLamp", *inside))
    layout._look((60, 60))
    assert "To do: a floor" in layout.text(True)
    with pytest.raises(ValueError, match="did not take Marble"):
        layout.floor({"room": "A3", "def_name": "Marble"})
    layout.floor({"room": "A3"})
    assert len(world.plans) == 25
    layout._look((60, 60))
    assert not layout._plans  # a floor on its way is not a wall
    assert "its floor, ordered, 25 cells to go" in layout.text(True) and supply.bill() == {"WoodLog": 75}
    with pytest.raises(ValueError, match="laid or ordered"):
        layout.floor({"room": "A3"})
    world.floors, world.plans, blocks = set(world.plans), {}, list(layout._blocks)
    from rimharness import sites
    sites._ground.clear()  # the next run, with the soil under the floor gone
    layout._look((60, 60))
    assert layout._blocks == blocks and "Complete" in layout.text(True)
    assert not layout._laying and not supply.bill()
    with pytest.raises(ValueError, match="has a floor already"):
        layout.floor({"room": "A3"})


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


def test_what_is_ordered_is_priced_and_someone_gets_it(monkeypatch: pytest.MonkeyPatch, sandbox: Path) -> None:
    world, have = Ground(monkeypatch), Counter({"WoodLog": 30, "Steel": 500})
    layout._look((60, 60))
    world.order(lot="A3")
    world.order(lot="A4", stuff_def="BlocksGranite")
    layout.building({"def_name": "Campfire", "x": 10, "z": 10})
    world.plans[10, 10] = "Campfire"
    layout._look((60, 60))  # the next turn remembers what each one is made of
    assert supply.bill() == {"WoodLog": 24 * 5 + 20 + 20, "BlocksGranite": 17 * 5 + 20}

    monkeypatch.setattr(stock, "_have", have)
    monkeypatch.setattr(stock, "_away", Counter({"WoodLog": 6}))
    monkeypatch.setattr(stock, "_tables", lambda: [{"thing_def": "Campfire"}])
    monkeypatch.setattr(stock, "makers", lambda item: ["TableStonecutter"])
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


def test_sizes_and_research_come_worked_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import prompts

    world = Ground(monkeypatch)
    world.stands = [("Wall", x, z) for x in range(50, 55) for z in range(50, 56) if x in (50, 54) or z in (50, 55)]
    layout._look((60, 60))
    room = next(r for r in layout._seen["rooms"])
    assert layout._where(room).endswith("(inside x=51..53, z=51..54: 3x4, 12 cells)")
    layout._researched[:] = [{"Electricity", "Batteries"}]
    assert "RESEARCH DONE (2): Batteries, Electricity. Anything else is not researched." in prompts._extend("construction_planner")
    assert "RESEARCH DONE" not in prompts._extend("map_analyst")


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
        places.furnish({"room": "A3", "as": "Spa"})
    places.furnish({"room": "a3", "as": "kitchen"})
    walls, pieces = sent[0]["blueprint"]["buildings"], sent[1]["blueprint"]["buildings"]
    assert len(walls) == 24 and [p["def_name"] for p in pieces] == ["FueledStove", "Shelf", "TorchLamp"]  # no power: not electric
    stove = pieces[0]
    rect = {n: r for n, r, _ in layout._lots()}["A3"]
    front = places._front((stove["rel_x"], stove["rel_z"]), stove["rotation"])
    assert rect[0] < front[0] < rect[2] and rect[1] < front[1] < rect[3]  # somebody can stand at it
    taken = [c for p in pieces for c in layout.footprint(p["rel_x"], p["rel_z"], layout._size(p["def_name"]), p["rotation"])]
    assert len(taken) == len(set(taken)) == 6 and front not in taken
    layout._look((60, 60))
    assert "FueledStove (ordered, not built), Shelf (ordered, not built)" in layout.text(True)
    assert "WHAT THE ROOMS ARE: Kitchen A3." in places.text(False) and "DiningRoom, eating at a table" in places.text(False)

    places.furnish({"room": "A4", "as": "dining room"})
    table, *seats = sent[-1]["blueprint"]["buildings"][:-1]
    assert table["def_name"] == "Table2x2c" and [s["def_name"] for s in seats] == ["Stool"] * 4  # chairs ask for Construction 4
    around = {n for c in layout.footprint(table["rel_x"], table["rel_z"], (2, 2), table["rotation"]) for n in layout._sides(c)}
    assert all((s["rel_x"], s["rel_z"]) in around for s in seats)
    layout._look((60, 60))
    with pytest.raises(ValueError, match="A4 got nothing new as DiningRoom: it has all its furniture"):
        places.furnish({"room": "A4", "as": "DiningRoom"})

    zones = []
    world_game = engine.game
    monkeypatch.setattr(engine, "game", lambda m, path, t=4, body=None: zones.append(body) if "zone/stockpile" in path else world_game(m, path, t, body))
    places.furnish({"room": "A5", "as": "storage"})  # shelves, and the stockpile that makes it hold things
    inside = layout._cells_of({"room": "A5"})[1]
    assert zones[-1]["name"] == "A5 storeroom" and (zones[-1]["point_a"]["x"], zones[-1]["point_b"]["z"]) == (
        min(c[0] for c in inside), max(c[1] for c in inside))
    assert "Shelf" in [b["def_name"] for b in sent[-1]["blueprint"]["buildings"]]


def test_what_lies_around_and_unforbid(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import stock, watch

    def thing(i: int, name: str, label: str, x: int, **more: object) -> dict:
        return {"thing_id": i, "def_name": name, "label": label, "stack_count": 1, "position": {"x": x, "z": 50}, **more}

    things = [thing(1, "Steel", "steel", 50), thing(2, "WoodLog", "wood", 70, is_forbidden=True, stack_count=40),
              thing(3, "Corpse_Hare", "hare (dead)", 60, is_forbidden=True, categories=["CorpsesAnimal"]),
              thing(4, "Corpse_Hare", "hare (dead)", 90, is_forbidden=True, categories=["CorpsesAnimal"]),
              thing(5, "Corpse_Human", "Kopp (dead)", 52, categories=["CorpsesHumanlike"]),
              thing(7, "Corpse_Human", "Buorg (dead)", 53, categories=["CorpsesHumanlike"]),
              thing(6, "Filth_Blood", "blood", 50, is_forbidden=True)]
    posts: list[tuple[str, object]] = []

    def ask(method: str, path: str, body: object = None) -> object:
        if method == "POST":
            posts.append((path, body))
        return things if "things" in path else []

    monkeypatch.setattr(stock, "_ask", ask)
    watch._attackers[9] = {"name": "wolf", "at": (62, 50), "down": False}
    stock._look((50, 50), 3)
    assert "LYING" not in stock.text(False)
    said = stock.text(False, unforbids=True).split("LYING AROUND", 1)[1]
    assert "- human (dead) x2, at 52,50, 2 cells from the base (1 more elsewhere): what they wore" in said
    assert "- hare (dead) x2, forbidden, at 60,50, 10 cells from the base (1 more elsewhere): meat and leather once " \
           "butchered. Attackers nearby: wolf" in said
    assert "- wood x40, forbidden, at 70,50" in said and "blood" not in said and "steel" not in said

    stock.unforbid({"item": "Corpse_Hare"})
    assert posts == [(stock.FORBID, {"map_id": 0, "thing_ids": [3, 4], "forbidden": False})]
    with pytest.raises(ValueError, match="forbidden now: wood"):
        stock.unforbid({"item": "hare (dead)"})
    stock.unforbid({"item": "all"})
    assert posts[-1][1]["thing_ids"] == [2]


def test_furniture_away_from_its_room_and_move_building(monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import places
    lab = {"name": "A1", "cells": {(10, 10), (11, 10)}, "things": {"Bed": 1}}
    layout._seen.update(rooms=[lab], drawing="...")
    buildings = [{"id": 5, "def": "SimpleResearchBench", "position": {"x": 30, "z": 30}},
                 {"id": 6, "def": "HandTailoringBench", "position": {"x": 10, "z": 10}},
                 {"id": 7, "def": "Bed", "position": {"x": 11, "z": 10}},
                 {"id": 8, "def": "SimpleResearchBench", "position": {"x": 11, "z": 10}},
                 {"id": 9, "def": "Wall", "position": {"x": 40, "z": 40}},
                 {"id": 10, "def": "Dresser", "position": {"x": 10, "z": 10}},
                 {"id": 11, "def": "FueledStove", "position": {"x": 50, "z": 50}, "type": "Building_WorkTable_HeatPush"}]
    posts = []

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if method == "POST":
            posts.append((path, body))
        return buildings

    monkeypatch.setattr(engine, "game", game)
    places.look()
    assert [(s["id"], s["where"]) for s in places._standing] == [(11, "outside every room"), (5, "outside every room"), (6, "in Bedroom A1"), (8, "in Bedroom A1")]
    said = places.text(True)
    assert "SimpleResearchBench id 5 at x=30,z=30, outside every room (belongs in Laboratory)" in said
    assert "move_building" not in said  # RIMAPI 2.0 cannot
    with pytest.raises(ValueError, match="cannot move buildings"):
        places.move_building({"building": 5, "x": 12, "z": 12})
    monkeypatch.setattr(engine, "_routes", {places.REINSTALL})
    assert "move_building takes one" in places.text(True)
    places.move_building({"building": "SimpleResearchBench", "x": 12, "z": 12, "rotation": 1})
    assert posts[-1] == (places.REINSTALL, {"map_id": 0, "building_id": 5, "rotation": 1, "position": {"x": 12, "y": 0, "z": 12}})
    with pytest.raises(ValueError, match="needs the new"):
        places.move_building({"building": 6})
