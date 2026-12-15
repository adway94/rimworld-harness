"""What RLE and the game tell the app while it plays: reports, events, the side panel's plan.

A part of HarnessApp (app.py): it is only ever used mixed into it."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
from rich.text import Text
from textual import work

from rimharness import agents, engine, history, models
from rimharness.screens import GOLD, PURPLE, STEP_MARKS


class Events:
    # ------------------------------------------------------------ what RLE tells us

    def poll(self) -> None:
        if not self.run_ or not self.tails:
            return
        alive = self.run_.alive()  # checked before reading, so the last lines are never lost
        new = [e for tail in self.tails for e in tail.read()]
        for e in sorted(new, key=lambda e: float(e.get("ts") or e.get("timestamp") or 0)):
            for take in (self.history.feed, self.on_report if "kind" in e else self.on_rle_event):
                try:
                    take(e)
                except (KeyError, TypeError, ValueError):
                    continue
        if new or self.painted != int(time.time()):
            self.painted = int(time.time())
            self.paint()
        if not alive and self.run_.proc is not None:
            code = self.run_.proc.returncode
            self.say(f"\nThe run ended{f' with error {code}' if code else ''}. The game is left paused.", "bold cyan")
            if code:
                self.say(self.run_.log_tail(), "grey62")
            self.end_run()

    def on_report(self, e: dict[str, Any]) -> None:
        """Reports from control.py."""
        kind = e["kind"]
        if kind == "taken":
            for o in self.queue:
                if o["id"] in e["ids"]:
                    self.say(f"→ The AI took your order: {o['text']}", f"bold {PURPLE}")
            for text in e.get("dropped", []):
                self.say(f"✂ Dropped: {text}", "grey62")
            if e.get("late"):
                self.say("  Some agents had already started: they get it next turn, right after this one.", "grey62")
            self.active = e.get("active", self.active)
            self.queue = [o for o in self.queue if o["id"] not in e["ids"]]
            self.sync()
        elif kind == "thinking":
            self.state, self.active = "thinking (game paused)", e["active"]
            self.roster = agents.look(agents.load())
            self.agents = dict.fromkeys(self.roster, "thinking")
        elif kind == "goal":
            self.on_goal(e)
        elif kind == "wiki":
            self.say(f"  ? {self.roster.get(e['agent'], (e['agent'], ''))[0]} looked up \"{e['question']}\" in the wiki: "
                     f"{e['found'][:160]}…", "yellow")
        elif kind == "alarm":
            self.say(f"⚠ {e['reason']}", "bold yellow")
        elif kind == "subturn":
            roles = e.get("roles")
            names = ", ".join(self.roster.get(r, (r.replace("_", " "), ""))[0] for r in roles or [])
            self.say("  It concerns the whole colony: the next turn starts now" if roles is None
                     else "  Already in hand: the game goes on" if not roles
                     else f"  The game waits while {names} answer{'s' if len(roles) == 1 else ''} it; then the turn goes on", "yellow")
        elif kind == "tamed":
            self.say(f"♥ {e['who']} won over {e['what']} after {e['tries']} attempts", "green")
        elif kind == "captured":
            self.say(f"♥ {e['who']} took {e['what']} prisoner; they will be invited to join", "green")
        elif kind == "tools":
            for a in e.get("asked") or []:
                self.say(f"  ⚒ {e.get('role', '?').replace('_', ' ')} asked {a['tool']} {a['asked']}: {a['answer'][:110]}", "grey62")
        elif kind == "same_map":
            self.say("· The map has not changed: the map reading of the last turn is used again", "grey62")
        elif kind == "questions":
            asked = e.get("asked") or []
            left = [a for a in asked if not a["found"]]
            by = sorted({a["found"] for a in asked if a["found"]})
            self.say(f"? {len(asked) - len(left)} of {len(asked)} questions of the last turn answered"
                     + (f" ({', '.join(by)})" if by else ""), "grey62")
            for a in left:
                self.say(f"  ? {self.roster.get(a['role'], (a['role'], ''))[0]}: {a['question']}: nothing found", "grey62")
        elif kind == "save_format":
            self.say(f"⚠ The saved game does not look as this harness knows it (another version of RimWorld?), so it could not "
                     f"{e['what']}. The save was left as it is.", "yellow")
        elif kind == "beds_set":
            self.say("· The game was loaded again to set beds or prisoners, which the mod can't do", "grey62")
        elif kind == "supply":
            self.on_supply(e["needs"])
        elif kind == "alerts":
            self.on_alerts(e)
        elif kind == "colony":
            if (before := self.history.turn(self.turn - 1)) and before.ran:
                hours = self.history.hours(before.number)
                self.say(f"⏱ The game ran {history.clock(before.ran)}"
                         + (f", {hours:.1f} hours in the colony" if hours else "")
                         + (f". Now it is {e['date']}." if e.get("date") else "."), "grey62")
        elif kind == "chief":
            self.on_chief(e)
        elif kind == "designated":
            name, color = self.roster["colony_chief"]
            title = self.roster.get(e.get("agent") or "", ("", ""))[0]
            self.say(Text.assemble((f"{name}  ", color), f"{e['alert']}: " + (f"{title or e['agent']} answers it. " if e.get("agent")
                                   else "it concerns everybody, the turn ends. "), (e.get("doing") or "", "grey62")))
        elif kind == "chief_error":
            self.agents["colony_chief"] = "failed"
            self.say(f"Chief  did not answer, so each agent decides on its own this turn ({e['reason']})", "red")
        elif kind == "base":
            for p in e["problems"]:
                if p.split(":")[0] not in self.base.get("told", ()):  # once each, not every turn
                    self.say(f"⌂ {p}", "yellow")
            self.base = {**e, "told": [p.split(":")[0] for p in e["problems"]]}
        elif kind == "goal_error":
            self.say(f"Goal  could not be reviewed this turn ({e['reason']})", "red")
        elif kind == "silent":
            self.state = f"waiting for the model ({e['seconds']} s)"
            if not e["answered"]:
                self.agents = dict.fromkeys(self.roster, "failed")
            self.say(f"✖ {self.who_failed(e)} The game stays paused; trying again in {e['seconds']} s.", "red")
            self.reconnect()
        elif kind == "held":
            self.state, self.paused = "stopped by a failure (Esc to try again)", True
            self.sync()
            self.say(f"■ Stopped. {self.who_failed(e)} It happened twice, so the turn was not played and the game "
                     "stays paused. Esc or /resume tries it again, /stop ends the run.", "bold red")
        elif kind == "interrupted":
            self.say("⚡ Turn interrupted: thinking again.", "bold yellow")
        elif kind == "running":
            self.state, self.seconds = f"running {e['seconds']:.0f} s", e["seconds"]
            self.save_turn()
        elif kind == "paused":
            self.state = "paused (Esc to resume)"
            self.say("⏸ Paused. Esc or /resume to carry on.", "yellow")
        elif kind == "resumed":
            self.say("▶ Resumed.", "yellow")

    def elapsed(self) -> str:
        """The clock of the turn: how long it has been thinking, or how long until the next one."""
        t = self.history.turn(self.turn)
        if not self.run_ or not t:
            return ""
        if self.state.startswith("thinking"):
            return f", {history.clock(time.time() - t.began)}"
        if self.state.startswith("running") and t.released:
            return f", next in {history.clock(t.released + self.seconds - time.time())}"
        return ""

    def who_failed(self, e: dict[str, Any]) -> str:
        if not e["answered"]:
            return "The model is not answering."
        names = ", ".join(self.roster.get(r, (r, ""))[0] for r in e["missing"])
        return f"Only {e['answered']} of {e['team']} agents answered (missing: {names})."

    @work(thread=True, exclusive=True, group="reconnect")
    def reconnect(self) -> None:
        """Asking for the models runs the server's "connect" command if it can't be reached."""
        if run := self.run_:
            try:
                srv = models.load().server(run.cfg["server"])
                engine.list_models({srv.name: srv})
            except engine.Problem as exc:
                self.call_from_thread(self.say, f"✖ {exc}", "red")

    def on_chief(self, e: dict[str, Any]) -> None:
        """What matters this turn, who does what and which colonists change work."""
        self.agents["colony_chief"] = "done"
        name, color = self.roster["colony_chief"]
        if e.get("quiet"):
            self.agents = {r: s if s != "thinking" else "" for r, s in self.agents.items()}
            self.say("☾ Quiet turn: nothing to order. The colony goes on with its work and the game runs longer.", "cyan")
        self.say(Text.assemble((f"{name}  ", color), "; ".join(f"{i}. {x}" for i, x in enumerate(e["priorities"], 1))))
        for role, (title, c) in self.roster.items():
            if task := e["tasks"].get(role):
                self.say(Text.assemble((f"  → {title}: ", c), (task, "grey62")))
        for who, types in e["work"].items():
            self.say(f"  ⚒ {who}: {', '.join(f'{w} {n}' for w, n in types.items())}", "grey62")

    def on_goal(self, e: dict[str, Any]) -> None:
        before = self.plan if self.plan.get("goal") == e["goal"] else {"steps": [], "status": ""}
        self.plan = e
        if e["status"] == "done":
            self.say(f"★ GOAL MET and consumed: {e['goal']}. The colony keeps living on its own."
                     if e.get("consumed") else f"★ GOAL MET: {e['goal']}", "bold green")
        elif [s["text"] for s in e["steps"]] != [s["text"] for s in before["steps"]]:
            self.say("◎ Plan for the goal", f"bold {PURPLE}")
            self.show_plan()
        else:
            old = {s["text"]: s["status"] for s in before["steps"]}
            for s in e["steps"]:
                if s["status"] != old[s["text"]]:
                    mark, style = STEP_MARKS[s["status"]]
                    self.say(f"◎ {mark} {s['text']}: {s['status']}", style)
        if e["note"]:
            self.say(f"  {'Blocked: ' if e['status'] == 'blocked' else ''}{e['note']}",
                     "red" if e["status"] == "blocked" else "grey62")

    def on_alerts(self, e: dict[str, Any]) -> None:
        """Say who takes an alert that is new or changes hands, and which were solved."""
        before = self.history.turn(self.turn - 1)
        old = {(a["label"], a["agent"]) for a in before.alerts} if before else set()
        for a in e["now"]:
            if a["agent"] and (a["label"], a["agent"]) not in old:
                who = self.roster.get(a["agent"], (a["agent"], ""))[0]
                self.say(f"! {a['label']} → {who}: {a['doing']}", "red" if a["priority"] == "Critical" else "yellow")
        for a in e["solved"]:
            self.say(f"! ✔ {a['label']}: solved" + (f" after {a['turns']} turns" if a["turns"] > 1 else ""), "green")

    def on_supply(self, needs: list[dict[str, Any]]) -> None:
        """Say once that a material is short and who gets it, and when the game shows it is there."""
        before = self.history.turn(self.turn - 1)
        old = {n["item"] for n in before.needs if n["have"] < n["need"]} if before else set()
        short = {n["item"]: n for n in needs if n["have"] < n["need"]}
        for item, n in short.items():
            if item not in old:
                who = self.roster.get(n["owner"], (n["owner"] or "nobody can get it here", ""))[0]
                self.say(f"⛏ {item} for what is ordered: {n['have']} of {n['need']} → {who}", "yellow")
        for item in old - short.keys():
            self.say(f"⛏ ✔ {item}: there is enough for what is ordered", "green")

    def show_plan(self) -> None:
        for s in self.plan.get("steps", []):
            mark, style = STEP_MARKS[s["status"]]
            owner = self.roster.get(s["owner"], (s["owner"], ""))[0]
            proof = s["measured"] or s["evidence"]
            self.say(Text.assemble((f"  {mark} ", style), s["text"],
                                   (f"  {owner}{': ' + proof if proof else ''}", "grey62")))

    def describe(self, kind: str, params: dict[str, Any], who: object) -> str:
        return history.describe(kind, params, self.names.get(str(who), f"colonist {who}") if who else "")

    def on_rle_event(self, e: dict[str, Any]) -> None:
        d, kind, role = e.get("data") or {}, e["event_type"], str(e.get("agent"))
        name, color = self.roster.get(role, (role, "grey62"))
        if kind == "tick_start":
            self.turn = e["tick"] + 1
            self.load_names()
            self.say(f"\n━━━ Turn {self.turn} ━━━", f"bold {GOLD}")
        elif kind == "deliberation":
            self.agents[role] = "done"
        elif kind == "provider_call":
            self.on_plan(name, color, json.loads(d.get("raw_output") or ""))
        elif kind == "error":
            self.agents[role] = "failed"
            self.say(f"{name}  contributed nothing this turn ({d.get('error_type')})", "red")
        elif kind == "conflict":
            self.say(f"▸ The team agreed on {d.get('output_actions')} orders", "bold cyan")
        elif kind == "action_exec":
            s = self.describe(d["action_type"], d.get("parameters") or {}, d.get("target"))
            self.say(f"  ✔ {s}" if d["success"] else f"  ✖ {s}: {d.get('error')}", "green" if d["success"] else "red")
        elif kind == "score":
            self.last_score, self.score = self.score, float(d["composite"])
            if t := self.history.turn(self.turn):
                slow = t.slowest()
                self.say(f"⏱ Thought {history.clock(t.thought)}. Tokens: read {history.amount(t.read)}, wrote "
                         f"{history.amount(t.wrote)}. Slowest: {self.roster.get(slow, (slow, ''))[0]} "
                         f"{history.clock(t.agents[slow].seconds) if slow else ''}", "grey62")

    def on_plan(self, name: str, color: str, plan: Any) -> None:
        if not isinstance(plan, dict) or not plan.get("summary"):
            return
        summary = " ".join(str(plan["summary"]).split())
        self.recent = [*self.recent, f"{name}: {summary[:400]}"][-8:]
        self.say(Text.assemble((f"{name}  ", f"bold {color}"), summary[:500] + ("…" if len(summary) > 500 else "")))
        actions, questions = plan.get("actions"), plan.get("questions")
        for a in actions if self.detail and isinstance(actions, list) else []:
            if isinstance(a, dict) and a.get("action_type") != "no_action":
                params = a["parameters"] if isinstance(a.get("parameters"), dict) else {}
                self.say(f"  ⎿ {self.describe(str(a.get('action_type')), params, a.get('target_colonist_id'))}: "
                         f"{str(a.get('reason', ''))[:220]}", "grey62")
        for q in questions[:3] if isinstance(questions, list) else []:
            self.say(f"  ? asks: {q} (answered next turn)", "yellow")

    @work(thread=True, exclusive=True, group="names")
    def load_names(self) -> None:
        try:
            names = {str(c["id"]): str(c["name"]) for c in engine.game("GET", "/api/v1/colonists")}
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return
        self.call_from_thread(self.set_names, names)

    def set_names(self, names: dict[str, str]) -> None:
        # a plain method, not dict.update: Textual counts the callback parameters with
        # inspect.signature, which refuses built-in methods
        self.names.update(names)
