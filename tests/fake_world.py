"""A RimWorld with RIMAPI and a model server, both pretend, over real HTTP.

Enough for the whole app to play turns with the real RLE: the game accepts every order, saves files, and
builds the beds it is asked for once time passes.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ORDERS = {  # what each kind of agent proposes; the rest only talk
    "construction_planner": [
        {"action_type": "blueprint", "target_colonist_id": None, "priority": 8, "reason": "everyone needs a bed",
         "parameters": {"def_name": "Bed", "x": 20 + 3 * i, "z": 20, "stuff_def": "WoodLog"}} for i in range(3)] + [
        {"action_type": "room", "target_colonist_id": None, "priority": 7, "reason": "shelter",
         "parameters": {"lot": lot, "stuff_def": "WoodLog"}} for lot in ("A1", "A2")] + [
        {"action_type": "floor", "target_colonist_id": None, "priority": 6, "reason": "clean", "parameters": {"room": "A1"}}],
    "resource_manager": [
        {"action_type": "work_priority", "target_colonist_id": "11", "priority": 5, "reason": "we need wood",
         "parameters": {"PlantCutting": 1}},
        {"action_type": "growing_zone", "target_colonist_id": None, "priority": 9, "reason": "food",
         "parameters": {"plant_def": "Plant_Rice", "x1": 36, "z1": 14, "x2": 43, "z2": 21}},
        {"action_type": "craft", "target_colonist_id": None, "priority": 3, "reason": "they eat raw food",
         "parameters": {"item": "MealSimple", "keep": 10}},
        {"action_type": "craft", "target_colonist_id": None, "priority": 4, "reason": "hunting",
         "parameters": {"item": "Bow_Short"}}],
}
STEPS = {"priorities": ["Wood, then beds"], "work": {"11": {"PlantCutting": 1}},
         "tasks": {"construction_planner": "Put three beds inside", "social_overseer": None},
         "steps": [{"text": "Three beds stand", "owner": "construction_planner", "status": "done", "evidence": "sure",
                    "check": {"type": "building", "defs": ["Bed"], "count": 3}}],
         "alerts": [{"alert": "Colonists need rescue", "agent": "medical_officer", "doing": "Carry Ana to a bed"}],
         "goal_met": True, "blocked": False, "note": "Beds first."}


class World:
    stockpile = (36, 14)  # one cell, inside the first farm the AI asks for

    def __init__(self, saves: Path, roles: dict[str, str]) -> None:
        """`roles` maps a text only that agent's prompt contains to the agent's name."""
        from rle.testing.mock_rimapi import MOCK_ROUTES

        self.saves, self.roles = saves, roles
        self.lock = threading.Lock()
        self.posts: list[tuple[str, Any]] = []  # what the game was told to do
        self.asked: list[tuple[str, dict[str, Any], str]] = []  # (agent, request, Authorization)
        self.stray: list[str] = []
        self.blueprints: list[dict[str, Any]] = []
        self.built: list[dict[str, Any]] = []
        self.tick = 300_000
        self.mute: set[str] = set()  # agents that get an error instead of an answer
        self.silence = 0  # how many more requests the model leaves unanswered
        self.ran_silent = 0  # times the game ran while the model was not answering
        self.orders = dict(ORDERS)
        self.events: list[tuple[str, Any]] = []  # what the game announces, as (kind, data)
        self.creatures: dict[tuple[int, int], dict[str, Any]] = {}  # what things-at finds on a cell besides plans
        self.quiet = False  # the chief sees nothing to order
        self.designated: dict[str, Any] = {"agent": None, "doing": "it concerns everybody"}  # who answers an unowned alert
        self.farms: list[dict[str, Any]] = []
        self.bills: list[dict[str, Any]] = []  # of the only workbench, a campfire
        people = [{**c, "id": 11 + i, "colonist_id": str(11 + i)}
                  for i, c in enumerate(MOCK_ROUTES["/api/v1/colonists"])]
        self.routes = {
            **MOCK_ROUTES, "/api/v1/version": {"rim_world_version": "1.7.0", "mod_version": "2.0.0"},
            "/api/v1/colonists": [{**c, "position": {"x": 40 + i, "y": 0, "z": 40}} for i, c in enumerate(people)],
            "/api/v1/map/zones?map_id=0": {"zones": [{"id": 4, "type": "Zone_Growing", "label": "Growing zone 1", "cells_count": 25}], "areas": []},
            "/api/v1/colonists/detailed": people, "/api/v1/ui/windows": [],
            "/api/v1/map/terrain?map_id=0": {"width": 80, "height": 80, "palette": ["Soil", "WaterShallow"],
                                             "grid": [80 * 5, 1, 80 * 75, 0], "floor_palette": [], "floor_grid": []},
            "/api/v1/map/plants?map_id=0": [{"def_name": "Plant_TreeOak", "position": {"x": 60 + i % 5, "y": 0, "z": 30 + i // 5}}
                                            for i in range(25)],
            "/api/v1/map/things?map_id=0": [
                {"def_name": "ComponentIndustrial", "stack_count": 30, "position": {"x": 41, "z": 41}},
                {"def_name": "Steel", "stack_count": 9, "position": {"x": 40, "z": 41}},
                {"thing_id": 9, "def_name": "Steel", "stack_count": 70, "position": {"x": 40, "z": 42}, "is_forbidden": True}],
            "/api/v1/map/work-tables": [{"id": 7, "thing_def": "Campfire", "bills_count": 0}],
            "/api/v1/buildings/recipes": [{"def_name": "CookMealSimpleBulk", "products": [{"thing_def": "MealSimple", "count": 4}]},
                                          {"def_name": "CookMealSimple", "products": [{"thing_def": "MealSimple", "count": 1}]}],
            "/api/v1/item/recipes": {"recipes": [{"produced_at": [{"def_name": "CraftingSpot"}]}]},
            "/api/v1/pawns/inventory": {"items": [], "apparels": [], "equipment": []},
            "/api/v1/work-list": {"work": ["PlantCutting", "Doctor"]},
            "/api/v1/quests?map_id=0": {"active_quests": [
                {"quest_def": "Beggars", "name": "Vagabonds", "state": "Ongoing", "expiry_hours": 8, "reward": [],
                 "description": "They want <color=#fff>2 medicine</color>."}]},
        }
        world = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None: ...

            def answer(self, code: int, data: Any) -> None:
                b = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self) -> None:
                if self.path == "/api/v1/events":
                    return self.announce()
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.answer(*world.get(self.path, json.loads(raw) if raw else None))

            def announce(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                sent = 0
                try:
                    while True:
                        for kind, data in world.events[sent:]:
                            self.wfile.write(f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode())
                            sent += 1
                        self.wfile.write(b": still here\n\n")
                        time.sleep(0.1)
                except OSError:
                    pass  # the listener left

            def do_PUT(self) -> None:
                self.do_POST()

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw) if raw else {}
                self.answer(*world.post(self.path, body, self.headers.get("Authorization") or ""))

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()

    # ------------------------------------------------------------ game

    def planned(self) -> list[tuple[str, int, int]]:
        return [(b["def_name"], o["position"]["x"] + b["rel_x"], o["position"]["z"] + b["rel_z"])
                for o in self.blueprints for b in (*o["blueprint"]["buildings"], *o["blueprint"]["floors"])]

    def get(self, path: str, body: Any = None) -> tuple[int, Any]:
        if path == "/v1/models":
            return 200, {"data": [{"id": "fake:1"}]}
        if path == "/api/v1/map/things-at":
            c = body["position"]
            here = [self.creatures[at]] if (at := (c["x"], c["z"])) in self.creatures else []
            return 200, {"success": True, "data": here + [{"def_name": f"Blueprint_{d}"} for d, x, z in self.planned()
                                                          if (x, z) == at]}
        if path == "/api/v1/map/buildings?map_id=0":
            return 200, {"success": True, "data": self.built}
        if path.startswith("/api/v1/map/zone/growing?"):
            return 200, {"success": True, "data": {"plant_def_name": "Plant_Corn"}}
        if path.startswith("/api/v1/buildings/bills"):
            return 200, {"success": True, "data": self.bills}
        if path == "/api/v1/game/state":
            return 200, {"success": True, "data": {
                **self.routes[path], "program_state": "Playing", "colonist_count": 3, "game_tick": self.tick,
                "tick": self.tick, "is_paused": True, "map_count": 1}}
        for key in (path, path.split("?")[0]):
            if key in self.routes:
                return 200, {"success": True, "data": self.routes[key]}
        return 404, {"success": False, "errors": ["no such route"]}

    def post(self, path: str, body: dict[str, Any], auth: str) -> tuple[int, Any]:
        if path == "/v1/chat/completions":
            with self.lock:
                if self.silence and body["messages"][0]["content"] != "OK":
                    self.silence -= 1
                    return 401, {"error": {"message": "nobody home"}}  # an error the client does not retry by itself
            answer = self.think(body, auth)
            return (200, answer) if answer else (401, {"error": {"message": "not for you"}})
        if path == "/api/v1/builder/check-zone":
            a, b = body["point_a"], body["point_b"]
            zones = [{"x": x, "z": z, "zone_type": "Stockpile"} for x, z in [self.stockpile]
                     if a["x"] <= x <= b["x"] and a["z"] <= z <= b["z"]]
            return 200, {"success": True, "data": {"can_build": not zones, "issues": {
                "terrain": [], "ores": [], "buildings": [], "zones": zones}}}
        with self.lock:
            self.posts.append((path, body))
            if path.startswith("/api/v1/buildings/bills/add"):
                self.bills.append({"load_id": len(self.bills) + 1, **body})
            if path == "/api/v1/map/zone/growing":
                self.farms.append(body)
            if path.startswith("/api/v1/game/save"):
                (self.saves / f"{body['file_name']}.rws").write_text("<gameVersion>1.7.0</gameVersion>", encoding="utf-8")
            elif "blueprint" in path and not path.endswith("/cancel"):
                self.blueprints.append(body)
            elif path.startswith("/api/v1/game/speed") and not path.endswith("speed=0"):  # time passes
                self.tick += 2500
                self.ran_silent += bool(self.silence or len(self.mute) > 1)
                self.built = [{"id": i, "def": d, "def_name": d, "position": {"x": x, "y": 0, "z": z},
                               "hit_points": 100.0, "max_hit_points": 100.0}
                              for i, (d, x, z) in enumerate(self.planned()) if d == "Bed"]  # the walls take longer
        return 200, {"success": True, "data": {}, "errors": [], "warnings": []}

    # ------------------------------------------------------------ model

    def think(self, body: dict[str, Any], auth: str) -> dict[str, Any] | None:
        text = "\n".join(str(m["content"]) for m in body["messages"])
        who = next((name for mark, name in self.roles.items() if mark in text), "")
        if body["messages"][0]["content"] == "OK":
            who = "warm_up"
        with self.lock:
            self.asked.append((who, body, auth))
            if not who:
                self.stray.append(text[:300])
        if who in self.mute:
            return None
        calm = {"quiet": True, "priorities": ["The rice grows"], "tasks": {}}
        plan = (self.designated if "no agent is in charge of" in text else calm if self.quiet else STEPS) if who == "chief" else {
            "actions": self.orders.get(who, [{"action_type": "no_action", "parameters": {}, "reason": "all good"}]),
            "summary": f"{who} is on it.", "confidence": 0.8, "to_chief": f"{who} needs hands"}
        return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(plan)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}}

    def prompts(self, who: str) -> list[str]:
        return ["\n".join(str(m["content"]) for m in b["messages"]) for w, b, _ in self.asked if w == who]
