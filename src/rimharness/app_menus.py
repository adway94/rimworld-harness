"""The app's windows: games, runs and turns, the team of agents, models, and questions.

A part of HarnessApp (app.py): it is only ever used mixed into it."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
from rich.text import Text
from textual import work

from rimharness import agents, engine, games, history, knowledge, models
from rimharness.goals import read_goal
from rimharness.screens import Editor, GOLD, Picker, Reader, TurnView, game_rows, model_rows, run_rows, turn_rows


class Menus:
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
