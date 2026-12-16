"""Offline tests of what happens while the game runs: alarms, attackers, alerts, animals, prisoners."""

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
from helpers import _person


def test_a_turn_is_cut_by_what_is_new(watched: dict) -> None:
    people = [{"name": "Ana", "health": 1.0, "hunger": 0.1}, {"name": "Leo", "health": 0.9, "hunger": 0.5}]
    alerts = [{"label": "Low food", "priority": "High"}]
    watched.update(colonists=people, alerts=alerts)
    assert watch.trouble() == ""  # it never had a first look
    watch.start()
    alerts.append({"label": "Low medicine", "priority": "High"})
    assert watch.trouble() == ""  # what was there already, or is minor, does not count
    people[1]["hunger"] = 0.05
    assert watch.trouble() == "Leo is urgently hungry"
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
    assert watch.trouble() == "Ana is urgently hungry" and watch.answers(team, owner) == ["farmer"]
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
    assert "Ana (id 1, Melee 5, Shooting ?): unarmed" in watch.armory() and "knife (weapon 50, melee" in watch.armory()
    assert "STILL DRAFTED (the game: a drafted colonist does not work, eat nor sleep" in watch.text() and "- Leo (id 2), drafted for 0 hours" in watch.text()
    old = {"source_def_name": "Cat", "age_ticks": watch.FRESH + 1}
    watched["detailed"][0] = person(1, "Ana", 10, "Sow", bite, old)
    look(2000)
    assert watch.armory() == ""  # the danger says it already
    said = watch.text()
    assert "squirrel (target 7) at x=12,z=10, health 100%, wounded Ana just now" in said and "target 8" not in said and "cat" not in said
    assert said.index("Ana (id 1)") < said.index("Leo (id 2)") and "Melee 5" in said
    assert "knife (weapon 50, melee" in said and "weapon 51, ranged" in said and "52" not in said

    with pytest.raises(ValueError, match="Enemies now: squirrel 7"):
        watch.attack({"colonist_id": "1", "target": "the squirrel"})
    watched["pawns"] = [*beasts, {"id": 1, "position": {"x": 60, "z": 10}}]
    watch.attack({"colonist_id": "1", "target": 7, "weapon": 50})
    assert [(b["job_def"], b["target_thing_id"], b["queue"]) for _, b in watched["posts"]] == [("Equip", 50, False), ("AttackMelee", 7, True)]
    watched["posts"].clear()
    watched["inventory"] = {"equipment": [rifle]}
    watch.attack({"colonist_id": "1", "target": 7})
    assert watched["posts"] == [("status", {"pawn_id": 1, "is_drafted": True}), (
        "job", {"pawn_id": 1, "job_def": "Goto", "queue": False, "target_position": {"x": 22, "y": 0, "z": 10}}), (
        "job", {"pawn_id": 1, "job_def": "AttackStatic", "queue": True, "target_thing_id": 7})]
    watched["posts"].clear()
    watched["pawns"] = [*beasts, {"id": 1, "position": {"x": 20, "z": 10}}]
    from rimharness import layout
    layout._built[(16, 10)] = "Wall"  # near enough, but a wall between: it would stand there waiting, as it did in a game
    watch.attack({"colonist_id": "1", "target": 7})
    assert [(b.get("job_def"), b.get("target_position")) for _, b in watched["posts"][1:]] == [
        ("Goto", {"x": 14, "y": 0, "z": 10}), ("AttackStatic", None)]
    layout._built.clear()

    beasts[0]["health"] = 0.05
    look(2100)
    assert "health 5%" in watch.text()  # it may be running still
    look(2600)
    assert "STANDING, AND STILL DRAFTED (" in watch.text() and "- Leo (id 2)" in watch.text() and 7 in watch._attackers  # it fell where it was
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


def test_a_recent_mod_sets_beds_and_prisoners_and_captures_with_the_game_s_own_job(jail: dict, sandbox: Path,
                                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import prison

    posts: list = []
    kind = {1: {"is_colonist": True}, 2: {"is_colonist": True}, 40: {"is_downed": True}, 41: {}, 60: {"is_animal": True},
            50: {"prisoner": {"resistance": 9.5, "recruitable": False, "interaction_mode": "MaintainOnly"}}}
    names = {1: "Vivo", 2: "Bob", 40: "Kopp", 41: "Yang", 50: "Roach", 60: "Hare"}
    before = engine.game

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if method == "POST":
            posts.append((path.rsplit("/", 1)[1], body))
            return None
        if "detailed?id=" in path:
            return {"colonist_work_info": {"current_job": "Ingest"}}  # the game dropped the capture
        if "map/pawns" in path:
            return [{"id": i, "name": names[i], "health": 1, "position": {"x": x, "y": 0, "z": z}, **kind[i]}
                    for i, (x, z) in jail["at"].items()]
        if "map/buildings" in path:
            return [{**b, "id": 900 + n} for n, b in enumerate(before(method, path, timeout, body))]
        return before(method, path, timeout, body)

    monkeypatch.setattr(engine, "game", game)
    monkeypatch.setattr(engine, "_routes", {prison.BEDS, prison.MODE, prison.CAPTURE})
    prison._look()
    assert prison._fallen.keys() == {40} and prison._held[50]["loyal"] and not posts and not jail["loads"]  # no passing copy

    layout.meant(jail["cells"], "PrisonCell")
    prison._look()
    beds = [b for what, b in posts if what == "bed"]
    assert beds and all(b["owner_type"] == "Prisoner" and not b["medical"] for b in beds) and not jail["loads"]
    prison._look()
    assert len(posts) == len(beds)  # the same beds are not set again

    prison.capture({"colonist_id": 1, "target": "Kopp"})
    assert posts[-1] == ("capture", {"pawn_id": 1, "target_pawn_id": 40})
    for _ in range(prison.TRIES):  # the game keeps dropping it: asked again, then given up with its reason
        prison.step()
    assert [p for p in posts if p[0] == "capture"] == [("capture", {"pawn_id": 1, "target_pawn_id": 40})] * prison.TRIES
    assert not prison._tasks and "the game dropped the order 3 times" in " ".join(games.oddities())
    prison.capture({"colonist_id": 1, "target": "Kopp"})
    kind[40] = {"prisoner": {"resistance": 12, "recruitable": True, "interaction_mode": "MaintainOnly"}}
    prison.step()
    assert not prison._tasks and engine.Tail(sandbox / "harness.jsonl").read()[-1]["kind"] == "captured"

    prison.prisoner({"target": 50, "do": "release"})
    prison._look()
    assert ("interaction", {"pawn_id": 40, "mode": "AttemptRecruit"}) in posts and ("interaction", {"pawn_id": 50, "mode": "Release"}) in posts

    layout.meant(jail["cells"], "Bedroom")  # the room has another use now
    del posts[:]
    prison._look()
    assert len(posts) == len(beds) and all(b == ("bed", {**b[1], "owner_type": "Colonist", "medical": False}) for b in posts)


def test_a_recent_mod_marks_the_animal_and_the_game_s_handlers_tame_it(zoo: dict, sandbox: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    marked: list = []

    def full(method: str, path: str, timeout: float = 4, body: dict | None = None) -> dict:
        marked.append(body)
        return {"success": True, "warnings": ["No animal in the area could be marked to tame"] if body["point_a"]["x"] == 20 else []}

    monkeypatch.setattr(engine, "game_full", full)
    monkeypatch.setattr(engine, "_routes", {"/api/v1/pawn/give-items"})
    older = engine.game

    def recent(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        said = older(method, path, timeout, body)
        if "animals" in path:  # a recent mod gives y 0 and z, an older one z as y
            for a in said:
                a["position"] = {"x": a["position"]["x"], "y": 0, "z": a["position"]["y"]}
        return said

    monkeypatch.setattr(engine, "game", recent)
    taming._look(zoo["tick"])
    assert taming._around[50]["at"] == (40, 10) and "give Handling to a good handler" in taming.text()
    taming.tame({"colonist_id": 1, "target": 50})
    assert marked == [{"map_id": 0, "type": "tame", "point_a": {"x": 40, "y": 0, "z": 10}, "point_b": {"x": 40, "y": 0, "z": 10}}]
    taming.step()
    assert not zoo["posts"]  # nobody is sent after it: the game does it
    zoo["faction"] = "PlayerColony"
    taming.step()
    assert not taming._tasks and engine.Tail(sandbox / "harness.jsonl").read()[-1]["kind"] == "tamed"


def test_weapons_are_a_reserve_with_the_best_gun_for_the_best_shooter(watched: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import layout

    game_data = {
        "Bow_Short": "ranged: range 22.9, damage 11, about 3.7 damage per second; made from WoodLog 30; made at CraftingSpot",
        "Gun_Revolver": "ranged: range 25.9, damage 12, about 6.3 damage per second; made from Steel 30; made at TableMachining; "
                        "requires research Gunsmithing",
        "Gun_BoltActionRifle": "ranged: range 36.9, damage 18, about 5.6 damage per second",
        "Gun_AssaultRifle": "ranged: range 30.9, damage 11 x3, about 10.9 damage per second",
        "MeleeWeapon_Knife": "melee: about 8.0 damage per second; made at CraftingSpot"}
    monkeypatch.setattr(knowledge, "weapons", lambda: [(d, f"{d} [Weapon]; {f}") for d, f in game_data.items()])
    monkeypatch.setattr(knowledge, "facts", lambda defs: [f"{defs[0]} [Weapon]; {game_data[defs[0]]}"])
    layout._researched[:] = [set()]

    def thing(i: int, name: str, x: int) -> dict:
        return {"thing_id": i, "label": name.split("_")[1].lower(), "def_name": name, "position": {"x": x, "z": 10},
                "categories": ["WeaponsMelee" if "Melee" in name else "WeaponsRanged"]}

    def person(i: int, name: str, shooting: int) -> dict:
        return {"colonist": {"id": i, "name": name, "health": 1, "position": {"x": 10, "y": 0, "z": 10}},
                "colonist_work_info": {"skills": [{"name": "Shooting", "level": shooting}, {"name": "Melee", "level": 3}]}}

    held = {1: [thing(60, "Gun_BoltActionRifle", 0)], 2: [thing(61, "MeleeWeapon_Knife", 0)], 3: []}
    watched.update(detailed=[person(1, "Ana", 4), person(2, "Leo", 9), person(3, "Eva", 2)], pawns=[], beasts=[],
                   things=[thing(70, "Gun_AssaultRifle", 12), thing(71, "Gun_Revolver", 13)])
    monkeypatch.setattr(engine, "game", lambda method, path, timeout=4, body=None: (
        {"equipment": held[int(path.rsplit("=", 1)[1])]} if "inventory" in path else watched[
            next(k for k in ("detailed", "pawns", "things") if k in path)]))
    watch._look(1000)
    watch._arms()
    said = watch.armory()
    assert "1 of 3 colonists hold a ranged weapon -> 2 TO GET" in said
    assert "Ana (id 1, Melee 3, Shooting 4): boltactionrifle (ranged, about 5.6 damage per second)" in said
    assert "Leo (Shooting 9) -> assaultrifle (weapon 70) instead of knife" in said  # the best shooter gets the best gun
    assert "Ana (Shooting 4) -> revolver (weapon 71) instead of boltactionrifle" in said and "Eva (Shooting 2) ->" not in said
    assert "GUNS THE COLONY CAN MAKE NOW (order them with craft): Bow_Short (about 3.7 damage per second; WoodLog 30; at CraftingSpot)." in said
    assert "Gun_Revolver (" not in said.split("MAKE NOW")[1]  # its research is not done


def test_a_tool_says_who_is_fit_to_fight_as_advice() -> None:
    from rimharness import tools

    gun = {"id": 5, "name": "revolver", "gun": True, "wear": False, "def": "Gun_Revolver", "at": (0, 0)}
    knife = {"id": 6, "name": "knife", "gun": False, "wear": False, "def": "MeleeWeapon_Knife", "at": (0, 0)}
    watch._weapons[:] = [{**gun, "id": 7}]
    watch._people[:] = [
        {"id": 1, "name": "Sugar", "health": 0.4, "job": "", "at": (0, 0), "skills": {"shooting": 6}, "weapon": None},
        {"id": 2, "name": "Axle", "health": 1.0, "job": "", "at": (0, 0), "skills": {"shooting": 14, "melee": 10}, "weapon": knife},
        {"id": 3, "name": "Tee", "health": 0.9, "job": "", "at": (0, 0), "skills": {"shooting": 8}, "weapon": gun},
        {"id": 4, "name": "Tia", "health": 0.3, "job": "Wait_Downed", "at": (0, 0), "skills": {}, "weapon": gun}]
    said = tools.answer("fit_to_fight", "{}").splitlines()
    assert said[0].startswith("Tee (id 3, Shooting 8, Melee 0, 90% health, revolver (ranged")
    assert said[0].endswith("): FIT")
    assert "Sugar (id 1" in said[-1] and said[-1].endswith(
        "NOT FIT: unarmed: hand to hand is the worst way to fight; equip a gun first; hurt, 40% health: a few hits down them")
    axle = tools.answer("fit_to_fight", '{"name": "axle"}')
    assert axle.endswith("NOT IDEAL: only a melee weapon; a gun lies around, better take it")
    assert "NOT FIT: down or nearly" in tools.answer("fit_to_fight", '{"name": "Tia"}')
    assert "Nobody called 'Leo'" in tools.answer("fit_to_fight", '{"name": "Leo"}')
    assert "fit_to_fight" in tools.offered("defense_commander")


def test_our_fallen_come_with_how_long_they_last_and_the_enemies_near_them(watched: dict) -> None:
    def person(i: int, name: str, x: int, down: bool, *hurts: dict) -> dict:
        return {"colonist": {"id": i, "name": name, "health": 0.3 if down else 1, "position": {"x": x, "y": 0, "z": 10}},
                "colonist_work_info": {"skills": [], "current_job": "Wait_Downed" if down else "Sow"},
                "colonist_medical_info": {"is_downed": down, "hediffs": list(hurts)}}

    cut = {"def_name": "Cut", "bleed_rate": 0.5, "source_def_name": "Human", "age_ticks": 50}
    lost = {"def_name": "BloodLoss", "severity": 0.5, "bleed_rate": 0}
    wolf = {"id": 7, "thing_id": 7, "health": 1, "def_name": "Wolf_Timber", "label": "timber wolf", "categories": ["Animals"],
            "position": {"x": 14, "y": 0, "z": 10}}
    watched.update(detailed=[person(1, "Tee", 10, True, cut, lost), person(2, "Leo", 40, False), person(3, "Ana", 70, False)],
                   pawns=[wolf], beasts=[wolf], things=[], inventory={"equipment": []},
                   colonists=[{"id": 1, "position": {"x": 10, "z": 10}}])
    watch._look(1000)
    assert watch.fallen().splitlines()[1] == ("- Tee (id 1) at x=10,z=10, bleeding: dies in about 24 hours if nobody tends them; "
                                              "no enemy near them; closest who could go: Leo 30 cells, Ana 60 cells")
    watch._attackers[7] = {"def": "Wolf_Timber", "name": "timber wolf", "animal": True, "at": (14, 10), "health": 1.0,
                           "down": False, "did": "", "seen": 1000}
    said = watch.text()
    assert "DANGER NOW" in said and "1 enemies within 12 cells of them" in said and "hold them off first" in said
    assert "FORCES: 1 of them standing against 0 of us up, armed and above half health. Fewer of us" in said
    from rimharness import chief
    chief._last_work.update({"2": {"Doctor": 1, "Cooking": 3}, "3": {"Cooking": 2}, "1": {"Doctor": 2}})
    assert "The only one up with Doctor on." in watch.text()  # Leo: Tee is down, Ana cooks too
    assert "Raiders carry off whoever lies down" in said and "rescue sends one colonist" in said
    posted: list = []
    watched["offers"] = True
    import rimharness.engine as engine
    old = engine.offers, engine.game
    engine.offers, engine.game = (lambda route: True), (lambda *a, **k: posted.append(a))
    try:
        watch.rescue({"colonist_id": 2, "target": 1})
        with pytest.raises(ValueError, match="OUR FALLEN"):
            watch.rescue({"colonist_id": 2})
        engine.offers = lambda route: False
        with pytest.raises(ValueError, match="Doctor work on"):
            watch.rescue({"colonist_id": 2, "target": 1})
    finally:
        engine.offers, engine.game = old
    assert posted == [("POST", "/api/v1/pawn/rescue", 10, {"pawn_id": 2, "target_pawn_id": 1})]
    del watch._attackers[7]
    assert watch.text().startswith("OUR FALLEN")  # with nobody to fight, the fallen are said alone


def test_a_newer_mod_shows_raiders_already_on_the_map(watched: dict) -> None:
    raider = {"id": 9, "thing_id": 9, "health": 1, "def_name": "Human", "label": "Waster", "categories": ["Pawns"],
              "position": {"x": 14, "y": 0, "z": 10}, "is_hostile": True, "is_downed": False}
    guest = {**raider, "id": 8, "thing_id": 8, "is_hostile": False}
    beaten = {**raider, "id": 7, "thing_id": 7, "is_downed": True}
    watched.update(detailed=[], pawns=[raider, guest, beaten], beasts=[raider, guest, beaten], things=[],
                   inventory={"equipment": []}, colonists=[])
    watch._look(1000)  # loaded mid-raid: no letter and no wound told of them
    assert [i for i, _ in watch._standing()] == [9]
    raider["is_downed"] = True
    watch._look(1001)
    assert watch._standing() == []


def test_each_fallen_enemy_comes_with_what_capturing_them_would_bring(jail: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from rimharness import prison

    before = engine.game
    skills = [{"name": "Shooting", "level": 13, "passion": 2}, {"name": "Cooking", "level": 8, "passion": 1},
              {"name": "Melee", "level": 2}, {"name": "Mining", "level": 5}, {"name": "Social", "level": 0, "totally_disabled": True}]

    def game(method: str, path: str, timeout: float = 4, body: dict | None = None) -> object:
        if "map/pawns" in path:
            down = {"is_downed": True, "fallen": {"bleed_out_hours": 5.25, "resistance_min": 10, "resistance_max": 20}}
            return [{"id": 40, "name": "Kopp", "health": 0.4, "position": {"x": 30, "y": 0, "z": 10}, **down},
                    {"id": 41, "name": "Yang", "health": 0.7, "position": {"x": 31, "y": 0, "z": 10}, "is_downed": True}]
        if "pawns/details?id=40" in path:
            return {"work_info": {"skills": skills, "traits": [{"label": "pessimist"}, {"label": "tough"}]},
                    "medical_info": {"hediffs": [{"bleed_rate": 0.5}, {"bleed_rate": 0.25}]}}
        if "pawns/details?id=41" in path:
            return {"work_info": {"skills": [], "traits": []}, "medical_info": {"hediffs": [{"bleed_rate": 0.3}]}}
        if "map/buildings" in path:
            return [{**b, "id": 900 + n} for n, b in enumerate(before(method, path, timeout, body))]
        return before(method, path, timeout, body)

    monkeypatch.setattr(engine, "game", game)
    monkeypatch.setattr(engine, "_routes", {prison.BEDS, prison.MODE, prison.CAPTURE})
    asyncio.run(prison.survey())
    said = prison.text()
    assert ("- Kopp (target 40) at x=30,z=10, health 40%, bleeds to death in 5.2 hours; best at Shooting 13 (burning passion), "
            "Cooking 8 (passion), Mining 5; never does Social; traits: pessimist, tough; as a prisoner their resistance would "
            "be 10 to 20") in said
    assert "- Yang (target 41) at x=31,z=10, health 70%, bleeding 30% of their blood a day" in said
    assert "SleepingSpot" not in said and "the rest can be left" in said


def test_the_drafted_are_named_every_turn_with_how_long_and_how_hungry(watched: dict) -> None:
    def person(i: int, name: str, job: str) -> dict:
        return {"colonist": {"id": i, "name": name, "health": 1, "position": {"x": 10, "y": 0, "z": 10}},
                "colonist_work_info": {"skills": [], "current_job": job}, "colonist_medical_info": {"hediffs": []}}

    boar = {"id": 7, "thing_id": 7, "health": 1, "def_name": "Boar", "label": "boar", "categories": ["Animals"],
            "is_hostile": True, "is_downed": False, "position": {"x": 60, "y": 0, "z": 60}}
    ours = [{"id": 1, "is_drafted": True, "hunger": 0.12, "position": {"x": 10, "z": 10}},
            {"id": 2, "is_drafted": False, "hunger": 0.8, "position": {"x": 10, "z": 10}}]
    watched.update(detailed=[person(1, "Dunkle", "Goto"), person(2, "Veli", "Sow")], pawns=[*ours, boar], beasts=[boar],
                   things=[], inventory={"equipment": []}, colonists=[{"id": 1, "position": {"x": 10, "z": 10}}])
    watch._look(1000)
    watch._look(1000 + 30 * watch.HOUR)  # a newer mod says who is drafted, whatever they are doing
    said = watch.text()
    assert "STILL DRAFTED (the game: a drafted colonist does not work, eat nor sleep" in said
    assert "- Dunkle (id 1), drafted for 30 hours, food 12% full" in said and "Veli (id 2), drafted" not in said
    ours[0]["is_drafted"] = False
    watch._look(1000 + 31 * watch.HOUR)
    assert "DRAFTED" not in watch.text() and 1 not in watch._drafted
