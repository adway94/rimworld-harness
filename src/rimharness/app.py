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
from typing import Any

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.suggester import SuggestFromList
from textual.widgets import Footer, Input, RichLog, Static

from rimharness import agents, engine, games, help, history
from rimharness.app_events import Events
from rimharness.app_input import Typing
from rimharness.app_menus import Menus
from rimharness.goals import read_goal
from rimharness.screens import GOLD, MODES, STEP_MARKS, Picker, model_rows  # noqa: F401  MODES, Picker, model_rows: also from here

LOGO = r"""
       .-''''-.
  _..-'  .-.   '-.._     █▀█ █ █▀▄▀█ █ █ █ █▀█ █▀█ █   █▀▄
 '-._   (   )    _.-'    █▀▄ █ █ ▀ █ ▀▄▀▄▀ █▄█ █▀▄ █▄▄ █▄▀
     ''--.....--''       H   A   R   N   E   S   S
        '-..-'
"""


class Prompt(Input):
    BINDINGS = [Binding("up", "app.recall", show=False), Binding("tab", "cursor_right", show=False),
                Binding("shift+tab", "app.cycle_mode", "Mode")]


class HarnessApp(Events, Menus, Typing, App[None]):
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
