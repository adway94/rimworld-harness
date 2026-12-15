"""The help of the app: every command, by topic, with what it does and an example."""

from __future__ import annotations

from difflib import get_close_matches

# topic: (title, what it is about, {command: (one line, the rest)})
TOPICS: dict[str, tuple[str, str, dict[str, tuple[str, str]]]] = {
    "play": ("PLAYING", "The AI plays in turns: it thinks with the game paused, gives its orders and lets the game run for a while.", {
        "/play": ("start playing on the chosen game", "/play goes on until you stop it; /play 10 plays only 10 turns. RimWorld has to be open at its "
                  "main menu or in a game. A save of yours is never written over: the AI continues on a copy named '<save> (AI)'."),
        "/stop": ("stop the AI, save and leave the game paused", "Go on later with /play."),
        "/pause": ("hold the AI when this turn ends (or Esc)", "The game stays paused and the AI waits. Esc or /resume carries on."),
        "/resume": ("carry on after a pause (or Esc)", ""),
        "/interval": ("seconds the game runs between turns", "/interval 300 lets the colony work five minutes before the AI thinks again, also in the game that is running. "
                      "If something happens meanwhile (an attack, somebody hurt or urgently hungry, a critical alert) the game waits while the agents it "
                      "concerns answer it, and then goes on; a death starts the next turn at once."),
        "/quit": ("stop everything and close (or Ctrl+Q)", "Closing the window does the same: nothing keeps running."),
    }),
    "orders": ("GIVING ORDERS", "Type what you want, in any language, and press Enter. Shift+Tab chooses when the AI gets it.", {
        "/mode": ("what Enter does with an order (or Shift+Tab)", "queue waits for the next turn. steer joins the turn being thought, without losing any work. "
                  "interrupt drops the turn and the earlier orders, and thinks again with this one. /mode steer chooses one."),
        "/queue": ("queue one order, whatever the mode", "/queue build a wall around the crops"),
        "/steer": ("steer with one order, whatever the mode", "/steer use stone, not wood"),
        "/interrupt": ("interrupt with one order, whatever the mode", "/interrupt everybody inside, now"),
        "/push": ("send the whole queue now (or Ctrl+S)", "The turn starts over with every queued order, and the ones in force stay."),
        "/edit": ("fix a queued order", "/edit 2 brings back the second one. The Up arrow brings back the last."),
        "/remove": ("drop a queued order", "/remove 2 drops the second one; /remove alone, the last."),
        "/goal": ("show the goal and its plan, or set it", "/goal three bedrooms and a kitchen. The AI splits it into steps, and every turn each step is measured on "
                  "the real game. It stays until it is met, while an order lasts a few turns."),
        "/clear": ("remove the goal", "The colony goes on surviving and growing by its own judgment."),
    }),
    "watch": ("SEEING WHAT HAPPENS", "The panel on the right shows the turn, the plan, who answers each alert and what is missing to build. "
              "PageUp and PageDown move the text.", {
        "/turns": ("review turn by turn what was asked, done and spent", "In this run or an older one. Enter opens a turn, and G plays on from it, on a copy."),
        "/base": ("draw the base as the AI sees it, and what it lacks", "Rooms with their names, free lots, and the problems it knows about."),
        "/search": ("look up the game's data and the guides", "/search bed shows what the AI would find about it."),
        "/prompt": ("read everything an agent was told in a turn", "/prompt construction shows the last turn; /prompt chief 12, turn 12. "
                    "The last five turns of the run are kept, the answers to alarms too."),
    }),
    "games": ("GAMES", "The AI saves its game every turn and keeps a copy of the last ones.", {
        "/games": ("choose which game the AI plays", "Also the copies of the last turns, named '<save> (AI) t12'."),
        "/game": ("choose a game by its name", "/game My colony"),
        "/new": ("create a game", "/new My colony starts with three crashlanded colonists, and asks for the storyteller, the difficulty and the world seed."),
        "/save": ("save the open game under a new name and keep playing it", "/save My colony"),
        "/open": ("open RimWorld", "It starts through Steam. Wait for the main menu before /play."),
    }),
    "team": ("THE AI AND ITS TEAM", "A chief decides what matters and gives each agent its task.", {
        "/model": ("pick the model and its server (or Ctrl+O)", ""),
        "/config": ("edit the model servers and the settings of each model", "It is checked before saving. Every setting is explained in examples/models.toml."),
        "/language": ("what the AI writes in", "It is the language of the game, so that names match the screen; talk to it in any language. "
                      "/language Spanish changes it and /language game goes back."),
        "/agents": ("turn agents on or off, edit them, add your own", "Changes apply from the next turn."),
        "/agent": ("have the AI write a new agent", "/agent keeps the animals fed. You review it before it joins."),
        "/help": ("this help", "/help orders explains a topic, and /help /steer one command."),
    }),
}
COMMANDS = {c: told for _, _, some in TOPICS.values() for c, told in some.items()}
KEYS = (("Enter", "send the order, in the mode shown under the log"), ("Shift+Tab", "change that mode"), ("Up", "bring back the last queued order"),
        ("Tab", "complete a command"), ("Ctrl+S", "send the queue now"), ("Esc", "pause and resume the AI"),
        ("Ctrl+D", "show or hide the detail of each answer"), ("PageUp PageDown", "move the text"), ("Ctrl+O", "choose the model"), ("Ctrl+Q", "stop everything and close"))


def like(name: str) -> str:
    """The command most like a mistyped one, if any."""
    return next(iter(get_close_matches(name, COMMANDS, 1, 0.6)), "")


def lines(about: str = "") -> list[tuple[str, str]]:
    """(text, style) of the help: all of it in short, one topic or one command in full."""
    word = about.strip().lower().lstrip("/")
    if f"/{word}" in COMMANDS and not (word in TOPICS and not about.strip().startswith("/")):
        short, more = COMMANDS[f"/{word}"]
        return [(f"/{word}: {short}", "bold cyan"), *([(f"  {more}", "")] if more else [])]
    if word in TOPICS:
        title, what, some = TOPICS[word]
        out = [(title, "bold"), (f"  {what}", "grey62")]
        for c, (short, more) in some.items():
            out += [(f"  {c}: {short}", "cyan"), *([(f"      {more}", "")] if more else [])]
        return out
    if word == "keys":
        return [("KEYS", "bold"), *((f"  {k:<16} {what}", "") for k, what in KEYS)]
    out = [(f"There is no help about '{about.strip()}'.", "yellow")] if word else []
    for title, what, some in TOPICS.values():
        out += [(title, "bold"), *((f"  {c:<11} {short}", "") for c, (short, _) in some.items())]
    return [*out, ("", ""), ("  ?question   talk to the AI without giving it an order", ""),
            (f"  More: /help and a topic ({', '.join([*TOPICS, 'keys'])}) or a command, such as /help /steer", "grey62")]
