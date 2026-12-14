"""The dialogs of the app: lists to pick from, the new-game form and the agent editor."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Label, OptionList, Select, Static, TextArea
from textual.widgets.option_list import Option

from rimharness import agents, games

Row = tuple[Text, Any]  # what it shows, what it returns; None can't be chosen


class Picker(ModalScreen[Any]):
    """A list; returns the value of the chosen row."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, title: str, rows: list[Row], current: Any = None) -> None:
        super().__init__()
        self.title_, self.rows = title, rows
        usable = [i for i, (_, v) in enumerate(rows) if v is not None]
        self.start = next((i for i in usable if rows[i][1] == current), usable[0] if usable else None)

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal"):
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
    rows: list[Row] = [(Text.assemble(games.TEST_TITLE, ("  always starts over, progress is not kept", "grey62")), "")]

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


class AgentEditor(ModalScreen[agents.Agent | None]):
    """Edits the text of an agent and saves it once it is valid."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Discard"), Binding("ctrl+s", "save", "Save", priority=True)]

    def __init__(self, text: str, old_name: str = "") -> None:
        super().__init__()
        self.text, self.old_name = text, old_name

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal wide"):
            yield Label(f"Actions: {', '.join(sorted(agents.ACTIONS))}\nSees: {', '.join(agents.SEES)}", classes="hint")
            yield TextArea(self.text)
            yield Static("", id="problem")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(TextArea).focus()

    def action_save(self) -> None:
        a, problems = agents.parse(self.query_one(TextArea).text)
        taken = {x.name for x in agents.load()} - {self.old_name}
        if a.name in taken:
            problems.append(f"there is already an agent named {a.name}")
        if self.old_name in agents.BUILTIN and a.name != self.old_name:
            problems.append("a built-in agent keeps its name; create a new one instead")
        if problems:
            self.query_one("#problem", Static).update(Text("\n".join(f"✖ {p}" for p in problems), style="red"))
            return
        agents.save(a, self.old_name)
        self.dismiss(a)
