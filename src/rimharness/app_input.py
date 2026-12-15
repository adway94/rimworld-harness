"""What the player types: the queue of orders, the modes, and the commands.

A part of HarnessApp (app.py): it is only ever used mixed into it."""

from __future__ import annotations

from rich.text import Text
from textual.widgets import Input, RichLog

from rimharness import agents, engine, games, guides, help, knowledge
from rimharness.goals import read_goal, write_goal
from rimharness.screens import MODES, PURPLE, NewGame, Team


class Typing:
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
