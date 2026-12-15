"""RimWorld Harness: the terminal app.

What Enter does with an order depends on the mode (Shift+Tab changes it): queue it for the next turn,
steer the current one, or interrupt it and start over. Ctrl+S pushes the whole queue now.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.suggester import SuggestFromList
from textual.widgets import Footer, Input, RichLog, Static

from rimharness import agents, engine, games, guides, help, history, knowledge, models
from rimharness.goals import read_goal, write_goal
from rimharness.screens import Editor, NewGame, Picker, Reader, Team, TurnView, game_rows, model_rows, run_rows, turn_rows

GOLD = "#e8b15c"
PURPLE = "#b48eff"
LOGO = r"""
       .-''''-.
  _..-'  .-.   '-.._     █▀█ █ █▀▄▀█ █ █ █ █▀█ █▀█ █   █▀▄
 '-._   (   )    _.-'    █▀▄ █ █ ▀ █ ▀▄▀▄▀ █▄█ █▀▄ █▄▄ █▄▀
     ''--.....--''       H   A   R   N   E   S   S
        '-..-'
"""
STEP_MARKS = {"done": ("✔", "green"), "doing": ("▸", "cyan"), "blocked": ("✖", "red"), "todo": ("·", "grey62")}

MODES = {
    "queue": ("waits for the next turn", PURPLE),
    "steer": ("adds to what the AI is doing, without discarding it", "#6cc3d5"),
    "interrupt": ("drops what the AI is doing and the previous orders, and does this now", "#ff8f5a"),
}


class Prompt(Input):
    BINDINGS = [Binding("up", "app.recall", show=False), Binding("tab", "cursor_right", show=False),
                Binding("shift+tab", "app.cycle_mode", "Mode")]


class HarnessApp(App[None]):
    TITLE = "RimWorld Harness"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { background: #14110f; }
    #log { width: 1fr; padding: 0 1; background: #14110f; scrollbar-size-vertical: 1; }
    #side { width: 38; height: 100%; padding: 0 1; background: #1d1916; border-left: solid #5a4632; }
    #side_text { width: 100%; }
    #prompt { border: round #b5803f; background: #1d1916; }
    Footer { background: #1d1916; }
    ModalScreen { align: center middle; background: #14110f 60%; }
    .modal { width: 84; height: auto; max-height: 85%; padding: 1 2; border: round #e8b15c; background: #1d1916; }
    .modal OptionList { height: auto; max-height: 26; background: #1d1916; border: none; }
    .modal.wide { width: 110; }
    .modal TextArea { height: 26; }
    #turn { height: auto; max-height: 100%; }
    #turn_text { width: 100%; }
    .modal .hint { color: #8a8078; }
    .buttons { height: auto; align-horizontal: right; }
    """
    BINDINGS = [
        Binding("ctrl+s", "push", "Push now", priority=True),
        Binding("escape", "pause", "Pause/resume"),
        Binding("ctrl+o", "model", "Model", priority=True),
        Binding("ctrl+d", "detail", "Detail", priority=True),
        Binding("pageup", "page(-1)", show=False, priority=True),
        Binding("pagedown", "page(1)", show=False, priority=True),
        Binding("ctrl+q", "quit_all", "Quit", priority=True),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.cfg = engine.load_config()
        if self.cfg["mode"] not in MODES:
            self.cfg["mode"] = "queue"
        self.run_: engine.Run | None = None
        self.state = "no run"
        self.queue: list[dict[str, Any]] = []
        self.active: list[dict[str, Any]] = []
        self.next_id, self.pushes, self.resumes, self.paused = 1, 0, 0, False
        self.turn, self.score, self.last_score = 0, 0.0, 0.0
        self.busy = ""  # creating or saving a game: a run can't start meanwhile
        self.loaded: games.Loaded | None = None
        self.run_started = 0.0
        self.base: dict[str, Any] = {}  # the last look at the base
        self.plan: dict[str, Any] = {}
        self.history = history.History()
        self.seconds = 0.0  # how long the game runs this time
        self.painted = 0  # the last second the clock was drawn
        self.roster = agents.look(agents.load())
        self.agents: dict[str, str] = {}
        self.names: dict[str, str] = {}
        self.detail = True
        self.recent: list[str] = []
        self.tails: list[engine.Tail] = []
        self.closing = threading.Event()

    # ------------------------------------------------------------ screen

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield RichLog(id="log", wrap=True, markup=False, highlight=False, max_lines=5000, min_width=20)
            with VerticalScroll(id="side"):  # a Static clips and never scrolls; this one does
                yield Static(id="side_text")
        yield Prompt(id="prompt", placeholder="Type an order. ?question, /help",
                     suggester=SuggestFromList(help.COMMANDS, case_sensitive=False))
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#log").can_focus = False
        self.say(Text(LOGO, style=GOLD, no_wrap=True))
        self.say("An AI runs your colony and you talk to it. Pick a game with /games or create one with /new, then /play.")
        self.say("Shift+Tab changes what Enter does with an order: queue, steer or interrupt. /help explains every "
                 "command.\n", "grey62")
        self.show_mode()
        self.query_one("#prompt").focus()
        self.set_interval(0.25, self.poll)
        self.paint()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Shortcuts of the main screen stay out of the dialogs, except quitting."""
        return len(self.screen_stack) == 1 or action not in {"push", "pause", "model", "detail", "page"}

    def say(self, s: str | Text, style: str = "") -> None:
        self.query_one("#log", RichLog).write(s if isinstance(s, Text) else Text(s, style=style))

    def paint(self) -> None:
        t = Text()

        def title(s: str) -> None:
            t.append(f"\n{s}\n", f"bold {GOLD}")

        title("RUN")
        color = {"thinking": "cyan", "running": "green", "paused": "yellow"}.get(self.state.split(" ")[0], "grey62")
        t.append("● ", color)
        t.append(f"{self.state}\n")
        if self.turn:
            total = int(self.run_.cfg["turns"]) if self.run_ else 0
            t.append(f"Turn {self.turn}{f' of {total}' if total else ''}{self.elapsed()}\n")
        if self.score:
            d = self.score - self.last_score
            arrow = (" ▲" if d > 0.005 else " ▼" if d < -0.005 else " =") if self.last_score else ""
            t.append(f"Score {self.score:.2f}{arrow}\n")
        if now := self.history.turn(self.turn):
            title("TOKENS")
            for label, some in (("turn", [now]), ("run", self.history.turns)):
                t.append(f"{label:<5}", "grey62")
                t.append(f"read {history.amount(sum(x.read for x in some)):<8}"
                         f"wrote {history.amount(sum(x.wrote for x in some))}\n")
        title("GAME")
        t.append(f"{self.cfg['game'] or games.TEST_TITLE}\n")
        t.append(f"AI writes in {engine.language(self.cfg)}\n", "grey62")
        title("MODEL")
        t.append(f"{self.cfg['model'] or '(none: /model)'}\n")
        t.append(f"{self.cfg['server']}\n", "grey62")
        goal = read_goal()
        title("GOAL")
        t.append(f"{goal or '(none)'}\n", "" if goal else "grey62")
        if goal and self.plan.get("goal") == goal:
            for s in self.plan["steps"]:
                mark, style = STEP_MARKS[s["status"]]
                t.append(f"{mark} ", style)
                t.append(s["text"], "grey62" if s["status"] == "done" else "")
                t.append(f" ({s['measured']})\n" if s["measured"] and s["status"] != "done" else "\n", "grey62")
            if self.plan["status"] == "done":
                t.append("★ Goal met\n", "bold green")
            elif self.plan["status"] == "blocked":
                t.append("Blocked: see the log\n", "bold red")
        if now and now.alerts:
            title("ALERTS")
            for a in now.alerts:
                t.append("! ", {"Critical": "bold red", "High": "yellow"}.get(a["priority"], "grey62"))
                t.append(a["label"], "grey62" if a["priority"] == "Medium" else "")
                who = self.roster.get(a["agent"], (a["agent"], ""))[0]
                t.append((f" {who}" if who else "") + (f" {a['turns']} turns" if a["turns"] > 1 else "") + "\n", "grey62")
        if now and now.needs:
            title("MATERIALS")
            for n in now.needs:
                short = n["have"] < n["need"]
                t.append("◌ " if short else "✔ ", "yellow" if short else "green")
                t.append(f"{n['item']} {n['have']}/{n['need']}", "" if short else "grey62")
                t.append(f" {self.roster.get(n['owner'], (n['owner'], ''))[0]}\n" if short else "\n", "grey62")
        title("AGENTS")
        for role, (name, c) in self.roster.items():
            s = self.agents.get(role, "")
            mark, style = {"done": ("✔ ", "green"), "failed": ("✖ ", "red"),
                           "thinking": ("◌ ", "cyan")}.get(s, ("· ", "grey62"))
            t.append(mark, style)
            t.append(f"{name:<15.15}" if s in ("done", "failed") else name, c if s else "grey62")
            if s in ("done", "failed") and now and (a := now.agents.get(role)):
                t.append(f" {history.clock(a.seconds):>5} {history.amount(a.wrote):>6}", "grey62")
            t.append("\n")
        title(f"QUEUE ({len(self.queue)})")
        for i, o in enumerate(self.queue, 1):
            t.append(f"{i}. {o['text']}\n")
        if not self.queue:
            t.append("empty\n", "grey62")
        if self.active:
            title("ORDERS IN FORCE")
            for o in self.active:
                t.append(f"{o['text']} ")
                t.append(f"({o['left']} turns)\n", "grey62")
        self.query_one("#side_text", Static).update(t)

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

    # ------------------------------------------------------------ queue

    def sync(self) -> None:
        """Hand the queue, the pushes and the pause over to RLE."""
        if self.run_ and self.run_.dir.exists():
            engine.write_json(self.run_.dir / "control.json", {
                "paused": self.paused, "resumes": self.resumes, "push": self.pushes, "orders": self.queue,
                "interval": self.cfg["interval"]})

    def order(self, text: str, mode: str) -> None:
        if not self.run_:
            mode = "queue"  # nothing to steer or interrupt yet
        self.queue.append({"id": self.next_id, "text": text, "mode": mode})
        self.next_id += 1
        if mode == "interrupt":
            self.paused = False
        self.sync()
        label = {"queue": "+ Queued", "steer": "↪ Steering", "interrupt": "⚡ Interrupting"}[mode]
        self.say(f"{label}: {text}", MODES[mode][1])
        self.paint()

    def show_mode(self) -> None:
        box, mode = self.query_one("#prompt", Input), self.cfg["mode"]
        box.styles.border = ("round", MODES[mode][1])
        box.border_title = f"{mode}: {MODES[mode][0]}"

    def set_mode(self, mode: str) -> None:
        self.cfg["mode"] = mode
        engine.write_json(engine.CONFIG, self.cfg)
        self.show_mode()

    def action_cycle_mode(self) -> None:
        names = list(MODES)
        self.set_mode(names[(names.index(self.cfg["mode"]) + 1) % len(names)])

    def action_push(self) -> None:
        box = self.query_one("#prompt", Input)
        s = box.value.strip()
        if s and not s.startswith(("/", "?")):
            box.value = ""
            self.order(s, "queue")
        if not self.run_:
            self.say("No active run: the queue waits until you type /play.", "yellow")
        elif not self.queue:
            self.say("The queue is empty: nothing to push.", "yellow")
        else:
            self.pushes += 1
            self.paused = False
            self.sync()
            self.say("⚡ Pushing the queue now.", "bold yellow")

    def action_recall(self) -> None:
        self.edit(len(self.queue))

    def edit(self, n: int) -> None:
        box = self.query_one("#prompt", Input)
        if not box.value.strip() and 1 <= n <= len(self.queue):
            box.value = self.queue.pop(n - 1)["text"]
            box.cursor_position = len(box.value)
            self.sync()
            self.paint()

    def action_pause(self) -> None:
        if not self.run_:
            return
        self.paused = not self.paused
        self.resumes += not self.paused
        self.sync()
        if self.paused:
            self.say("⏸ Will pause when this turn ends.", "yellow")

    def action_detail(self) -> None:
        self.detail = not self.detail
        self.say(f"Show each agent's proposals: {'on' if self.detail else 'off'}", "grey62")

    def action_page(self, direction: int) -> None:
        log = self.query_one("#log", RichLog)
        log.scroll_page_up() if direction < 0 else log.scroll_page_down()

    # ------------------------------------------------------------ run

    def play(self, turns: int) -> None:
        if self.run_ or self.busy:
            self.say(f"{self.busy or 'A run is already active'}. {'Wait for it.' if self.busy else '/stop ends it.'}",
                     "yellow")
            return
        self.run_ = engine.Run({**self.cfg, "turns": turns})
        self.state, self.paused, self.pushes, self.loaded = "getting ready", False, 0, None
        self.turn, self.score, self.last_score = 0, 0.0, 0.0
        self.agents, self.active, self.recent, self.tails, self.plan = {}, [], [], [], {}
        self.history = history.History()
        self.paint()
        self.prepare(self.run_)

    def call_from_thread(self, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        """Textual waits for the callback to finish. Closing waits for the threads, so both would wait forever."""
        self.call_later(callback, *args, **kwargs)

    def tell(self, s: str) -> None:
        """Progress line from a worker thread."""
        self.call_from_thread(self.say, f"· {s}", "grey62")

    @work(thread=True, group="run")
    def prepare(self, run: engine.Run) -> None:
        try:
            self.tell(f"RimWorld {games.ensure_ready()} is ready")
            if engine.another_run():
                raise engine.Problem("Another AI run is already active. Close it first.")
            if run.cfg["game"]:
                games.find(run.cfg["game"])  # fail before waiting for the model
            parallel = run.prepare_model(self.tell)
            for name in games.back_up_autosaves():
                self.tell(f"Copied your {name} to {games.BACKUPS}")
            loaded = games.load(run.cfg["game"], self.tell, run.stopped)
        except engine.Cancelled:
            return
        except Exception as exc:
            known = isinstance(exc, engine.Problem)
            self.call_from_thread(self.failed, run, str(exc) if known else f"{type(exc).__name__}: {exc}")
            return
        self.call_from_thread(self.launch, run, parallel, loaded)

    def failed(self, run: engine.Run, why: str) -> None:
        if self.run_ is run:
            self.say(f"✖ {why}", "red")
            self.end_run()

    def launch(self, run: engine.Run, parallel: int, loaded: games.Loaded) -> None:
        if self.run_ is not run:  # stopped while it was loading
            return
        self.loaded, self.run_started = loaded, time.time()
        run.dir.mkdir(parents=True, exist_ok=True)
        self.history.about = {"game": loaded.title, "save": loaded.save_to, "model": run.cfg["model"]}
        engine.write_json(run.dir / "run.json", self.history.about)
        self.sync()
        self.tails = [engine.Tail(run.dir / "events.jsonl"), engine.Tail(run.dir / "harness.jsonl")]
        run.start(parallel, loaded.population, loaded.day)
        engine.keep_awake(True)
        self.state = "starting the AI"
        self.say(f"▶ {loaded.title}: day {loaded.day}, {loaded.population} colonists.", "bold green")
        self.paint()

    def end_run(self) -> None:
        run, self.run_ = self.run_, None
        engine.keep_awake(False)
        if run:
            run.stop()
            if self.turn:
                self.keep_progress()
        if self.loaded:
            games.note_autosaves(self.run_started)
        self.state, self.agents, self.active, self.paused = "no run", {}, [], False
        self.paint()

    def keep_progress(self) -> None:
        if self.loaded and self.loaded.save_to and not self.busy:
            self.busy = "Saving the game"
            self.save_game(self.loaded.save_to)

    def save_turn(self) -> None:
        """Save the AI's game every turn, plus a copy under its turn to go back to."""
        if self.loaded and self.loaded.save_to and not self.busy and self.turn:
            self.busy = "Saving the game"
            self.save_game(self.loaded.save_to, self.turn)

    @work(thread=True, group="save")
    def save_game(self, name: str, turn: int = 0) -> None:
        try:
            games.save(name)
            if turn:
                games.snapshot(name, turn, int(self.cfg.get("save_keep") or 0))
            self.call_from_thread(self.saved, name, "", turn)
        except Exception as exc:
            self.call_from_thread(self.saved, name, str(exc), turn)

    def saved(self, name: str, problem: str, turn: int = 0) -> None:
        self.busy = ""
        if problem:
            self.say(f"✖ {problem}", "red")
        else:
            self.say(f"· Saved as '{name}'{f', turn {turn}' if turn else ''}", "grey62")
            if name == self.loaded.save_to and (self.cfg["game"] or games.TEST_TITLE) == self.loaded.title != name:
                self.choose_game(name, quiet=True)  # next time, carry on from the AI's copy
        if turn and not self.run_:
            self.keep_progress()  # the run ended during this save, before its final one
            if self.busy:
                return
        if self.closing.is_set():
            self.exit()

    def action_quit_all(self) -> None:
        self.closing.set()
        self.end_run()
        if self.busy == "Saving the game":
            self.say("Saving before closing...", "yellow")
        else:
            self.exit()

    # ------------------------------------------------------------ games

    @work(thread=True, exclusive=True, group="games")
    def load_games(self) -> None:
        saves = games.saves()
        try:
            version = games.ensure_ready()
        except engine.Problem as exc:
            version = ""
            self.call_from_thread(self.say, f"! {exc}", "yellow")
        self.call_from_thread(self.pick_game, saves, version)

    def pick_game(self, saves: list[games.Save], version: str) -> None:
        self.push_screen(Picker("Which game should the AI play? (Enter accepts, Esc cancels)",
                                game_rows(saves, version), self.cfg["game"]),
                         lambda name: None if name is None else self.choose_game(name))

    def choose_game(self, name: str, quiet: bool = False) -> None:
        self.cfg["game"] = name
        engine.write_json(engine.CONFIG, self.cfg)
        if not quiet:
            later = " Used from the next run." if self.run_ else " /play starts it."
            self.say(f"Game: {name or games.TEST_TITLE}.{later}", "cyan")
        self.paint()

    def pick_run(self) -> None:
        runs = history.runs()
        if not runs:
            self.say("No turn has been played yet: /play first.", "yellow")
            return
        self.push_screen(Picker("Runs. Enter shows its turns, Esc closes", run_rows(runs), wide=True),
                         lambda i: None if i is None else self.show_turns(runs[i][1]))

    def show_turns(self, h: history.History, at: int | None = None) -> None:
        def chosen(n: int | None) -> None:
            if n == 0:
                self.pick_run()
            elif n:
                self.push_screen(TurnView(h, n, self.roster, games.names()), left)

        def left(result: tuple[str, int] | None) -> None:
            what, n = result or ("", at or 0)
            if what == "go":
                self.choose_game(games.turn_save(h.about["save"], n))
            else:
                self.show_turns(h, n)

        self.push_screen(Picker("Turns. Enter opens one, Esc closes", turn_rows(h), at or h.turns[-1].number, wide=True), chosen)

    def new_game(self, choice: tuple[str, str, str, str] | None) -> None:
        if choice:
            self.busy = "Creating a game"
            self.state = "creating a game"
            self.paint()
            self.create_game(*choice)

    @work(thread=True, group="games")
    def create_game(self, name: str, storyteller: str, difficulty: str, seed: str) -> None:
        problem = ""
        try:
            for a in games.back_up_autosaves():
                self.tell(f"Copied your {a} to {games.BACKUPS}")
            games.create(name, storyteller, difficulty, seed, self.tell, self.closing)
        except engine.Cancelled:
            return
        except Exception as exc:
            problem = str(exc) if isinstance(exc, engine.Problem) else f"{type(exc).__name__}: {exc}"
        self.call_from_thread(self.created, name, problem)

    def created(self, name: str, problem: str, state: str = "no run") -> None:
        self.busy, self.state = "", state
        if problem:
            self.say(f"✖ {problem}", "red")
            self.paint()
        else:
            self.say(f"✔ '{name}' is ready.", "green")
            self.choose_game(name)

    @work(thread=True, group="save")
    def save_as(self, name: str) -> None:
        try:
            games.ensure_ready()
            games.save(name)
            self.call_from_thread(self.saved_as, name, "")
        except Exception as exc:
            self.call_from_thread(self.saved_as, name, str(exc))

    def saved_as(self, name: str, problem: str) -> None:
        if self.run_ and self.loaded and not problem:  # from now on the run saves there
            self.loaded = replace(self.loaded, title=name, save_to=name)
        self.created(name, problem, self.state)
        if self.closing.is_set():
            self.exit()

    # ------------------------------------------------------------ agents

    def team_changed(self, what: str) -> None:
        self.roster = agents.look(agents.load())
        self.say(f"Agents: {what}.{' From the next turn.' if self.run_ else ''}", "cyan")
        self.paint()

    def edit_agent(self, name: str | None) -> None:
        if name is None:
            return
        known = {a.name: a for a in agents.load()}
        text = agents.render(known[name]) if name else agents.render(agents.Agent(
            "my_agent", "One short sentence.", frozenset({"work_priority"}), ("colonists",), True,
            "You ... Say what its job is, its priorities in order, and what to leave to others."))
        self.open_editor(text, name)

    def open_editor(self, text: str, old_name: str = "") -> None:
        hint = f"Actions: {', '.join(sorted(agents.ACTIONS))}\nSees: {', '.join(agents.SEES)}"
        self.push_screen(Editor(text, hint, lambda t: agents.save_text(t, old_name)),
                         lambda t: t and self.team_changed(f"{agents.parse(t)[0].title} saved"))

    @work(thread=True, exclusive=True, group="draft")
    def draft_agent(self, request: str) -> None:
        team = "\n".join(f"- {a.name}: {a.description}" for a in agents.load())
        messages = [{"role": "system", "content": agents.DRAFT},
                    {"role": "user", "content": f"Existing agents (pick a new name):\n{team}\n\nRequest: {request}"}]
        try:
            text = engine.interruptible(lambda: engine.ask(self.cfg, messages), self.closing)
        except engine.Cancelled:
            return
        except (httpx.HTTPError, ValueError, KeyError, engine.Problem) as exc:
            self.call_from_thread(self.say, f"✖ Could not ask the model: {exc}", "red")
            return
        text = "\n".join(x for x in text.splitlines() if not x.strip().startswith("```")).strip() + "\n"
        self.call_from_thread(self.open_editor, text)

    def show_prompt(self, arg: str) -> None:
        """Everything an agent was told in a turn of this run, or of the last one."""
        words = arg.split()
        turn = int(words.pop()) if words and words[-1].isdigit() else 0
        wanted = " ".join(words).lower().replace(" ", "_")
        roster = agents.look(agents.load())
        role = next((r for r, (name, _) in roster.items() if wanted and (r == wanted or name.lower().startswith(wanted)
                                                                        or r.startswith(wanted) or wanted in r)), "")
        if not role:
            self.say(f"Which agent? /prompt and one of: {', '.join(n for n, _ in roster.values())}", "yellow")
            return
        runs = sorted(p for p in engine.RUNS.glob("*") if (p / "prompts").is_dir()) if engine.RUNS.exists() else []
        folder = self.run_.dir if self.run_ else runs[-1] if runs else None
        kept = sorted((int(p.parent.name[1:]), p) for p in (folder / "prompts").glob(f"t*/{role}*.txt")) if folder else []
        chosen = [p for n, p in kept if n == (turn or (kept[-1][0] if kept else 0))]
        if not chosen:
            have = sorted({n for n, _ in kept})
            self.say(f"No prompt of {roster[role][0]} kept" + (f" for turn {turn}; there are turns {', '.join(map(str, have))}." if have else
                                                             " yet: they are kept from the moment an agent is asked."), "yellow")
            return
        number = int(chosen[0].parent.name[1:])
        text = "\n\n".join(("=== ANSWERING AN ALARM, LATER IN THE TURN ===\n\n" if "-alarm" in p.stem else "")
                           + p.read_text(encoding="utf-8") for p in sorted(chosen, key=lambda p: "-alarm" in p.stem))
        self.push_screen(Reader(text, f"{roster[role][0]}, turn {number}: everything it was told. Esc closes."))

    # ------------------------------------------------------------ models and questions

    def action_model(self) -> None:
        self.say("· Looking for models...", "grey62")
        self.load_models()

    @work(thread=True, exclusive=True, group="models")
    def load_models(self) -> None:
        try:
            servers = engine.list_models(models.load().servers)
        except engine.Problem as exc:
            self.call_from_thread(self.say, f"✖ {exc}", "red")
            return
        self.call_from_thread(self.pick_model, servers)

    def edit_models(self) -> None:
        def save(text: str) -> list[str]:
            if not (problems := models.parse(text)[1]):
                models.FILE.write_text(text, encoding="utf-8")
            return problems

        models.create()
        self.push_screen(
            Editor(models.FILE.read_text(encoding="utf-8-sig"), f"{models.FILE}\nexamples/models.toml explains every "
                   "setting. Never write an API key here, only the name of its variable.", save),
            lambda t: t and self.say("Model settings saved. Used from the next run.", "cyan"))

    def pick_model(self, servers: dict[str, list[tuple[str, str]]]) -> None:
        self.push_screen(Picker("Pick a model (Enter accepts, Esc cancels)", model_rows(servers),
                                (self.cfg["server"], self.cfg["model"])), self.model_picked)

    def model_picked(self, choice: tuple[str, str] | None) -> None:
        if not choice:
            return
        self.cfg["server"], self.cfg["model"] = choice
        engine.write_json(engine.CONFIG, self.cfg)
        self.say(f"Model: {choice[1]} on {choice[0]}.{' Used from the next run.' if self.run_ else ''}", "cyan")
        self.paint()

    @work(thread=True, group="questions")
    def ask(self, question: str) -> None:
        try:
            colonists = json.dumps(engine.game("GET", "/api/v1/colonists/detailed"), ensure_ascii=False)[:9000]
        except (httpx.HTTPError, ValueError):
            colonists = "(the game is not answering)"
        system = (
            "You are the AI running a RimWorld colony, talking with the player. "
            f"Answer in {engine.language(self.cfg)}, "
            "short and concrete. Use only this data; if something is not there, say so.\n\n"
            f"Player's goal: {read_goal() or 'none'}\nPlan for it: {json.dumps(self.plan, ensure_ascii=False)}\n"
            "Latest decisions:\n" + "\n".join(self.recent)
            + "\n\nGame data:\n" + "\n".join(knowledge.search(question, 6)) + f"\n\nColonists now:\n{colonists}"
        )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": question}]
        try:
            answer = engine.interruptible(lambda: engine.ask(self.cfg, messages), self.closing)
        except engine.Cancelled:
            return
        except (httpx.HTTPError, ValueError, KeyError, engine.Problem) as exc:
            self.call_from_thread(self.say, f"✖ Could not ask the model: {exc}", "red")
            return
        self.call_from_thread(self.say, Text.assemble(("AI  ", f"bold {GOLD}"), answer or "(no answer)"))

    # ------------------------------------------------------------ input

    def on_input_submitted(self, event: Input.Submitted) -> None:
        s, event.input.value = event.value.strip(), ""
        if s.startswith("?"):
            if s[1:].strip():
                self.say(f"\n> {s[1:].strip()}", "bold")
                self.ask(s[1:].strip())
        elif s.startswith("/"):
            cmd, _, arg = s.partition(" ")
            self.command(cmd.lower(), arg.strip())
            if cmd.lower() != "/quit":
                self.paint()
        elif s:
            self.order(s, self.cfg["mode"])

    def command(self, cmd: str, arg: str) -> None:
        num = int(arg) if arg.isdigit() else 0
        if cmd == "/play":
            self.play(num)
        elif cmd == "/stop":
            if self.run_:
                self.end_run()
                self.say("■ Run stopped. The game is left paused.", "bold yellow")
            else:
                self.say("No active run.", "yellow")
        elif cmd == "/games":
            self.load_games()
        elif cmd == "/game":
            try:
                self.choose_game(games.find(arg) if arg else "") if arg else self.load_games()
            except engine.Problem as exc:
                self.say(f"✖ {exc}", "red")
        elif cmd == "/new":
            if self.run_ or self.busy:
                self.say(f"{self.busy or 'A run is active: /stop it first'}.", "yellow")
            else:
                self.push_screen(NewGame(arg), self.new_game)
        elif cmd == "/save":
            if problem := f"{self.busy}, wait for it." if self.busy else games.check_name(arg):
                self.say(problem, "yellow")
            else:
                self.busy = "Saving the game"
                self.save_as(arg)
        elif cmd == "/open":
            self.say("Opening RimWorld through Steam...", "cyan")
            games.open_game()
        elif cmd == "/turns":
            self.show_turns(self.history) if self.history.turns else self.pick_run()
        elif cmd == "/base":
            if not self.base.get("drawing"):
                self.say("The AI looks at the base when a turn starts: /play first.", "yellow")
            else:
                self.say(self.base["drawing"], "grey82")
                self.say("\n".join([*self.base["rooms"], *(f"✖ {p}" for p in self.base["problems"])]) or "No rooms yet.")
        elif cmd == "/agents":
            self.push_screen(Team(self.team_changed), self.edit_agent)
        elif cmd == "/agent":
            if arg:
                self.say("· Writing the agent; you can review it before saving...", "grey62")
                self.draft_agent(arg)
            else:
                self.say("Say what it should do: /agent keeps the animals fed", "yellow")
        elif cmd in ("/pause", "/resume"):
            if self.paused != (cmd == "/pause"):
                self.action_pause()
        elif cmd == "/model":
            self.action_model()
        elif cmd == "/config":
            self.edit_models()
        elif cmd == "/goal":
            if arg:
                write_goal(arg)
            goal = read_goal()
            self.say(f"◎ Goal: {goal or '(none)'}", f"bold {PURPLE}")
            if goal and self.plan.get("goal") == goal:
                self.show_plan()
            elif goal and self.run_:
                self.say("  The plan comes with the next turn.", "grey62")
        elif cmd == "/clear":
            write_goal("")
            self.say("◎ No goal: back to the default strategy.", PURPLE)
        elif cmd == "/push":
            if arg:
                self.order(arg, "queue")
            self.action_push()
        elif cmd == "/mode":
            if arg.lower() in MODES:
                self.set_mode(arg.lower())
            for name, (what, color) in MODES.items():
                mark = "●" if name == self.cfg["mode"] else " "
                self.say(Text.assemble((f"  {mark} {name:<10}", color), what))
        elif cmd[1:] in MODES:
            if arg:
                self.order(arg, cmd[1:])
            else:
                self.say(f"{cmd} needs the order: {cmd} build a wall", "yellow")
        elif cmd == "/edit":
            self.edit(num or len(self.queue))
        elif cmd == "/remove":
            n = num or len(self.queue)
            if 1 <= n <= len(self.queue):
                self.say(f"- Removed: {self.queue.pop(n - 1)['text']}", PURPLE)
                self.sync()
        elif cmd == "/prompt":
            self.show_prompt(arg)
        elif cmd == "/search":
            told = [f"{p.title}: {p.text}" for p in guides.search(arg, 2)]
            for x in [*knowledge.search(arg, 5), *told] or ["no results"]:
                self.say(f"  ⎿ {x}", "grey62")
        elif cmd == "/interval":
            if num:
                self.cfg["interval"] = num
                engine.write_json(engine.CONFIG, self.cfg)
                self.sync()
            self.say(f"The game runs {self.cfg['interval']} s between turns" + (", from the next turn on." if num and self.run_ else "."), "cyan")
        elif cmd == "/language":
            if arg:
                self.cfg["language"] = "" if arg.lower() in ("game", "auto", "default") else arg[:40].capitalize()
                engine.write_json(engine.CONFIG, self.cfg)
            self.say(f"The AI writes in {engine.language(self.cfg)}"
                     + (", the language of the game" if not self.cfg["language"] else " (/language game goes back to the game's)")
                     + (", from the next run on." if arg and self.run_ else ". Talk to it in any language."), "cyan")
        elif cmd == "/quit":
            self.action_quit_all()
        elif cmd == "/help":
            for x, style in help.lines(arg):
                self.say(x, style)
        else:
            near = help.like(cmd)
            self.say(f"There is no {cmd}." + (f" Did you mean {near}?" if near else "") + " /help shows every command.", "yellow")


def main() -> None:
    app = HarnessApp()

    def on_close() -> None:
        run, loaded = app.run_, app.loaded
        if run:
            run.stop()
            if loaded and loaded.save_to and app.turn:
                try:  # the game writes the file on its own: the window has only seconds to live
                    games.save(loaded.save_to, wait=False)
                except engine.Problem:
                    pass

    engine.tie_to_window(on_close)
    try:
        app.run()
    finally:
        on_close()
    os._exit(app.return_code or 0)  # do not wait for network threads still in flight


if __name__ == "__main__":
    main()
