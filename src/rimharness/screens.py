"""The dialogs of the app: lists to pick from, the new-game form and the agent editor."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Label, OptionList, Select, Static, TextArea
from textual.widgets.option_list import Option

from rimharness import agents, games, history
from rimharness.history import amount, clock

GOLD = "#e8b15c"
PURPLE = "#b48eff"
STEP_MARKS = {"done": ("✔", "green"), "doing": ("▸", "cyan"), "blocked": ("✖", "red"), "todo": ("·", "grey62")}

MODES = {
    "queue": ("waits for the next turn", PURPLE),
    "steer": ("adds to what the AI is doing, without discarding it", "#6cc3d5"),
    "interrupt": ("drops what the AI is doing and the previous orders, and does this now", "#ff8f5a"),
}


Row = tuple[Text, Any]  # what it shows, what it returns; None can't be chosen


class Picker(ModalScreen[Any]):
    """A list; returns the value of the chosen row."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, title: str, rows: list[Row], current: Any = None, wide: bool = False) -> None:
        super().__init__()
        self.title_, self.rows, self.wide = title, rows, wide
        usable = [i for i, (_, v) in enumerate(rows) if v is not None]
        self.start = next((i for i in usable if rows[i][1] == current), usable[0] if usable else None)

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal wide" if self.wide else "modal"):
            yield Label(self.title_)
            yield OptionList(*(Option(t, disabled=v is None) for t, v in self.rows))

    def on_mount(self) -> None:
        o = self.query_one(OptionList)
        o.highlighted = self.start
        o.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.rows[event.option_index][1])


def model_rows(servers: dict[str, list[tuple[str, str]]]) -> list[Row]:
    rows: list[Row] = []
    for server, models in servers.items():
        rows.append((Text(server if models else f"{server}  (not reachable)", style="bold cyan"), None))
        rows += [(Text.assemble(f"  {m}", ("  ● loaded" if status == "loaded" else "", "green")), (server, m))
                 for m, status in models]
    return rows


def game_rows(saves: list[games.Save], version: str) -> list[Row]:
    """`version` is the running game's, or "" when it is closed."""
    rows: list[Row] = [(Text.assemble(games.TEST_TITLE, ("  starts a new one; progress is kept in a save of its own", "grey62")), "")]

    def add(title: str, some: list[games.Save]) -> None:
        if some:
            rows.append((Text(title, style="bold cyan"), None))
        for s in some:
            notes = [f"{s.when:%Y-%m-%d %H:%M}"]
            if version and s.version.split(".")[:2] != version.split(".")[:2]:
                notes.append(f"made in {s.version}, may not load")
            if s.missing:
                notes.append(f"{len(s.missing)} mods missing")
            rows.append((Text.assemble(f"  {s.name}", (f"  {', '.join(notes)}", "yellow" if notes[1:] else "grey62")),
                         s.name))

    add("Played by the AI", [s for s in saves if s.ours])
    add("Yours (the AI continues on a copy)", [s for s in saves if not s.ours])
    return rows


def run_rows(runs: list[tuple[Path, history.History]]) -> list[Row]:
    rows: list[Row] = []
    for i, (p, h) in enumerate(runs):
        d, n = p.name, len(h.turns)
        when = f"{d[:4]}-{d[4:6]}-{d[6:8]} {d[9:11]}:{d[11:13]}"
        rows.append((Text.assemble(f"{when}  {n:>3} turn{'s' if n != 1 else ' '}  ", (h.about.get("game") or "", "bold"), (
            f"  {h.about.get('model') or ''}  read {amount(sum(t.read for t in h.turns))}, "
            f"wrote {amount(sum(t.wrote for t in h.turns))}", "grey62")), i))
    return rows


def turn_rows(h: history.History) -> list[Row]:
    """One line per turn, the newest last; 0 is the way to the other runs."""
    rows: list[Row] = [(Text("Other runs...", style="cyan"), 0),
                       (Text("turn  thought  ran     read   wrote  orders  score", style="bold cyan"), None)]
    for t in h.turns:
        refused = len(t.orders) - t.accepted
        rows.append((Text.assemble(
            f"{t.number:>4} {clock(t.thought):>8} {clock(t.ran) if t.ran else "-":>5} {amount(t.read):>8} {amount(t.wrote):>7}  ",
            (f"✔{t.accepted:<3}", "green"), (f"✖{refused:<3}" if refused else "    ", "red"), f"{t.score:>5.2f}  " if t.score else "       ",
            ("☾ " if t.quiet else "", "cyan"), ((t.priorities or t.trouble or [""])[0][:44], "grey62")), t.number))
    return rows


class TurnView(ModalScreen[tuple[str, int] | None]):
    """Everything about one turn. Returns ("back", turn) or ("go", turn) to play on from its save."""

    BINDINGS = [Binding("escape", "leave('back')", "Back"), Binding("left", "step(-1)", "Previous", priority=True),
                Binding("right", "step(1)", "Next", priority=True), Binding("g", "leave('go')", "Play on from this turn")]

    def __init__(self, h: history.History, number: int, roster: dict[str, tuple[str, str]], saves: set[str]) -> None:
        super().__init__()
        self.h, self.number, self.roster, self.saves = h, number, roster, saves

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal wide"), VerticalScroll(id="turn"):
            yield Static(id="turn_text")
        yield Footer()

    def on_mount(self) -> None:
        self.show()
        self.query_one("#turn").focus()

    def show(self) -> None:
        self.query_one("#turn_text", Static).update(turn_page(self.h, self.number, self.roster, self.can_go()))
        self.query_one("#turn").scroll_home(animate=False)

    def can_go(self) -> bool:
        save = self.h.about.get("save")
        return bool(save) and games.turn_save(save, self.number) in self.saves

    def action_step(self, by: int) -> None:
        if self.h.turn(self.number + by):
            self.number += by
            self.show()

    def action_leave(self, what: str) -> None:
        if what == "go" and not self.can_go():
            self.notify("The save of this turn is not there any more. Only the last ones are kept.", severity="warning")
            return
        self.dismiss((what, self.number))


def turn_page(h: history.History, number: int, roster: dict[str, tuple[str, str]], can_go: bool) -> Text:
    t, page = h.turn(number), Text()
    assert t is not None
    people = t.colony.get("people") or {}

    def title(s: str, more: str = "") -> None:
        page.append(f"\n{s}", "bold #e8b15c")
        page.append(f"  {more}\n" if more else "\n", "grey62")

    page.append(f"Turn {number} of {h.turns[-1].number}", "bold")
    page.append("".join(f"  {x}" for x in (h.about.get("game"), t.colony.get("date")) if x) + "\n", "grey62")
    hours = h.hours(number)
    page.append(f"Thought {clock(t.thought)}" + (f", started over {t.interrupted}x" if t.interrupted else "")
                + (f". The game ran {clock(t.ran)}" if t.ran else "") + (f", {hours:.1f} hours in the colony" if hours else "") + ".\n")
    page.append(f"Tokens: read {amount(t.read)}, wrote {amount(t.wrote)}." + (f" Score {t.score:.2f}." if t.score else "") + "\n")
    if t.colony:
        after = (h.turn(number + 1) or t).colony
        page.append("Colony: " + f"{len(people)} colonists, " + ", ".join(
            f"{k} {t.colony.get(k, 0):.0f}" + (f" → {after[k]:.0f}" if after is not t.colony and k in after else "")
            for k in ("food", "wood")) + ".\n")
    if t.quiet:
        page.append("☾ Quiet turn: the chief saw nothing to order, and the colony went on with its work.\n", "cyan")
    for x in t.trouble:
        page.append(f"✖ {x}\n", "red")
    page.append("G plays on from this turn, on a copy.\n" if can_go else "", "cyan")
    if t.player:
        title("YOUR ORDERS")
        page.append("".join(f"- {x}\n" for x in t.player))
    if t.priorities:
        title("WHAT MATTERED")
        page.append("".join(f"{i}. {x}\n" for i, x in enumerate(t.priorities, 1)))
    if t.note:
        page.append(f"{t.note}\n", "grey62")
    if t.alerts or t.solved:
        title("ALERTS", "of the game, and who answered")
        for a in t.alerts:
            who = roster.get(a["agent"], (a["agent"], ""))[0]
            page.append(f"! {a['label']}", {"Critical": "bold red", "High": "yellow"}.get(a["priority"], "grey62"))
            page.append((f" → {who}: {a['doing']}" if who else "") + (f" ({a['turns']} turns)" if a["turns"] > 1 else "") + "\n", "grey62")
        page.append("".join(f"✔ {a['label']}: solved\n" for a in t.solved), "green")
    if t.needs:
        title("MATERIALS", "for what was ordered and not built yet")
        for n in t.needs:
            short = n["have"] < n["need"]
            page.append(f"{'◌' if short else '✔'} {n['item']} {n['have']} of {n['need']}"
                        + (f" → {roster.get(n['owner'], (n['owner'], ''))[0] or 'nobody can get it here'}" if short else "") + "\n",
                        "" if short else "grey62")
    if t.work:
        title("WHO CHANGED WORK")
        page.append("".join(f"{who}: {', '.join(f'{w} {n}' for w, n in types.items())}\n" for who, types in t.work.items()))
    title("ORDERS", f"{t.accepted} accepted, {len(t.orders) - t.accepted} refused")
    for o in t.orders:
        who = str(o.get("target") or "")
        what = history.describe(o["action_type"], o.get("parameters") or {}, people.get(who, who and f"colonist {who}"))
        page.append(f"✔ {what}\n" if o["success"] else f"✖ {what}: {o.get('error')}\n", "green" if o["success"] else "red")
    title("AGENTS", "time, tokens read and written")
    for name, a in sorted(t.agents.items(), key=lambda x: x[0] != history.CHIEF):
        shown, color = roster.get(name, (name, ""))
        page.append(f"{shown:<15}", f"bold {color}".replace("bold bold", "bold"))
        page.append(f"{clock(a.seconds):>6} {amount(a.read):>8} {amount(a.wrote):>8}\n", "grey62")
        if a.failed:
            page.append(f"  ✖ {a.failed}\n", "red")
        if task := t.tasks.get(name):
            page.append(f"  → {task}\n", "cyan")
        if a.summary:
            page.append(f"  {a.summary}\n")
        for x in a.asked():
            params = x["parameters"] if isinstance(x.get("parameters"), dict) else {}
            who = str(x.get("target_colonist_id") or "")
            page.append(f"  ⎿ {history.describe(str(x['action_type']), params, people.get(who, who))}: {x.get('reason') or ''}\n", "grey62")
    return page


class NewGame(ModalScreen[tuple[str, str, str, str] | None]):
    """Returns (name, storyteller, difficulty, seed)."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, name: str = "") -> None:
        super().__init__()
        self.name_ = name

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal"):
            yield Label("New game: three crashlanded colonists")
            yield Input(self.name_, placeholder="Name", id="name")
            yield Select([(k, v) for k, v in games.STORYTELLERS.items()], value="Cassandra", allow_blank=False,
                         id="storyteller")
            yield Select([(k, v) for k, v in games.DIFFICULTIES.items()], value="Medium", allow_blank=False,
                         id="difficulty")
            yield Input(placeholder="World seed (empty = random)", id="seed")
            yield Static("", id="problem")
            with Horizontal(classes="buttons"):
                yield Button("Create", variant="primary", id="create")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#name").focus()

    def on_input_submitted(self) -> None:
        self.create()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.create() if event.button.id == "create" else self.dismiss(None)

    def create(self) -> None:
        name = self.query_one("#name", Input).value.strip()
        if problem := games.check_name(name):
            self.query_one("#problem", Static).update(Text(problem, style="red"))
            return
        self.dismiss((name, str(self.query_one("#storyteller", Select).value),
                      str(self.query_one("#difficulty", Select).value), self.query_one("#seed", Input).value.strip()))


class Team(ModalScreen[str | None]):
    """The agents; returns the name of the one to edit, or "" for a new one."""

    BINDINGS = [
        Binding("escape", "dismiss(None)", "Close"), Binding("space", "toggle", "On/off", priority=True),
        Binding("n", "dismiss('')", "New"), Binding("delete", "delete", "Delete / restore"),
    ]

    def __init__(self, changed: Callable[[str], None]) -> None:
        super().__init__()
        self.changed, self.team = changed, agents.load()

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal"):
            yield Label("Agents. Enter edits, Space turns on or off. Changes apply from the next turn.")
            yield OptionList()
        yield Footer()

    def on_mount(self) -> None:
        self.fill(0)
        self.query_one(OptionList).focus()

    def fill(self, at: int) -> None:
        o = self.query_one(OptionList)
        o.clear_options()
        for a in self.team:
            kind = "" if a.builtin and not a.edited else "  (edited)" if a.builtin else "  (yours)"
            o.add_option(Option(Text.assemble(
                ("● " if a.enabled else "○ ", "green" if a.enabled else "grey50"),
                (a.title, "bold" if a.enabled else "grey50"), (kind, "yellow"), (f"\n  {a.description}", "grey62"))))
        o.highlighted = min(at, len(self.team) - 1)

    def selected(self) -> tuple[int, agents.Agent]:
        i = self.query_one(OptionList).highlighted or 0
        return i, self.team[i]

    def action_toggle(self) -> None:
        i, a = self.selected()
        if a.enabled and sum(x.enabled for x in self.team if x.name != "map_analyst") == 1 and a.name != "map_analyst":
            self.notify("At least one agent has to stay on.", severity="warning")
            return
        agents.toggle(a)
        self.team = agents.load()
        self.fill(i)
        self.changed(f"{a.title}: {'off' if a.enabled else 'on'}")

    def action_delete(self) -> None:
        i, a = self.selected()
        if not a.edited:
            self.notify("This built-in agent has not been changed.")
            return
        agents.delete(a.name)
        self.team = agents.load()
        self.fill(i)
        self.changed(f"{a.title}: {'restored' if a.builtin else 'deleted'}")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.team[event.option_index].name)


class Reader(ModalScreen[None]):
    """Shows a long text to read and copy."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Close")]

    def __init__(self, text: str, hint: str) -> None:
        super().__init__()
        self.text, self.hint = text, hint

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal wide"):
            yield Label(self.hint, classes="hint", markup=False)
            yield TextArea(self.text, read_only=True)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(TextArea).focus()


class Editor(ModalScreen[str | None]):
    """Edits a text. `save` stores it and returns its problems; without any, the editor closes with the text."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Discard"), Binding("ctrl+s", "save", "Save", priority=True)]

    def __init__(self, text: str, hint: str, save: Callable[[str], list[str]]) -> None:
        super().__init__()
        self.text, self.hint, self.save = text, hint, save

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal wide"):
            yield Label(self.hint, classes="hint", markup=False)
            yield TextArea(self.text)
            yield Static("", id="problem")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(TextArea).focus()

    def action_save(self) -> None:
        text = self.query_one(TextArea).text
        if problems := self.save(text):
            self.query_one("#problem", Static).update(Text("\n".join(f"✖ {p}" for p in problems), style="red"))
            return
        self.dismiss(text)
