"""Choosing, creating, loading and saving games.

The AI never writes over a save it did not create: playing one of yours continues on a copy named
"<save> (AI)". Autosaves you made are copied aside before a run, because the game rotates them while it plays.
"""

from __future__ import annotations

import datetime as dt
import difflib
import json
import logging
import mmap
import os
import re
import shutil
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import httpx

from rimharness import DATA, HOME, control, engine, knowledge, memory
from rimharness.engine import Problem

logger = logging.getLogger("rimharness")

LOCAL = Path.home() / "AppData/LocalLow/Ludeon Studios/RimWorld by Ludeon Studios"
SAVES = LOCAL / "Saves"
MODS_CONFIG = LOCAL / "Config/ModsConfig.xml"
BACKUPS = DATA / "save-backups"
INDEX = DATA / "games.json"
TEST = "rle_crashlanded_v1"  # RLE's starting colony; chosen as "" in the settings
TEST_TITLE = "Test colony"
STEAM = "steam://rungameid/294100"
MOD, MOD_URL = "redeyedev.rimapi", "https://github.com/IlyaChichkov/RIMAPI"
STORYTELLERS = {"Cassandra Classic": "Cassandra", "Phoebe Chillax": "Phoebe", "Randy Random": "Randy"}
DIFFICULTIES = {"Peaceful": "Peaceful", "Community builder": "Easy", "Adventure story": "Medium",
                "Strive to survive": "Rough", "Blood and dust": "Hard", "Losing is fun": "Extreme"}
TURN_SAVE = re.compile(r"^(?P<base>.+) t(?P<turn>\d+)$")
LOADING = "(rimharness loading)"  # ends the name of a copy that lives only while it loads
Say = Callable[[str], None]


@dataclass(frozen=True)
class Save:
    name: str
    when: dt.datetime
    version: str
    ours: bool  # created by the harness
    missing: tuple[str, ...]  # mods it uses that are not active now


@dataclass(frozen=True)
class Loaded:
    title: str
    save_to: str  # where the AI's progress goes; "" = not kept
    population: int
    day: int


# ---------------------------------------------------------------- save files

def _index() -> dict[str, Any]:
    try:
        return {"ours": [], "autosaves": {}, **json.loads(INDEX.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return {"ours": [], "autosaves": {}}


def _file(name: str) -> Path:
    return SAVES / f"{name}.rws"


def _header(p: Path) -> tuple[str, list[str]]:
    with open(p, encoding="utf-8", errors="replace") as f:
        head = f.read(60_000)
    version = re.search(r"<gameVersion>(.*?)</gameVersion>", head)
    mods = re.search(r"<modIds>(.*?)</modIds>", head, re.S)
    return (version[1].split(" ")[0] if version else "?"), re.findall(r"<li>(.*?)</li>", mods[1]) if mods else []


def active_mods() -> set[str]:
    try:
        node = ET.parse(MODS_CONFIG).find("activeMods")
    except (OSError, ET.ParseError):
        return set()
    return {(li.text or "").lower() for li in node} if node is not None else set()


def saves() -> list[Save]:
    """Every save except RLE's own, newest first."""
    ours, active, out = set(_index()["ours"]), active_mods(), []
    for p in SAVES.glob("*.rws"):
        if p.stem == TEST:
            continue
        try:
            version, mods = _header(p)
            when = dt.datetime.fromtimestamp(p.stat().st_mtime)
        except OSError:
            continue
        missing = tuple(m for m in mods if active and m.lower().removesuffix("_steam") not in active)
        out.append(Save(p.stem, when, version, p.stem in ours, missing))
    return sorted(out, key=lambda s: s.when, reverse=True)


def check_name(name: str) -> str:
    """What is wrong with a name for a new game, or ""."""
    if not name.strip():
        return "Give the game a name."
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name != name.strip(" .") or len(name) > 60:
        return 'The name can\'t contain < > : " / \\ | ? * nor be longer than 60 characters.'
    if name.lower() in {p.stem.lower() for p in SAVES.glob("*.rws")}:
        return f"There is already a game named '{name}'."
    return ""


def find(name: str) -> str:
    """The exact name of an existing save, or a Problem that helps."""
    names = [p.stem for p in SAVES.glob("*.rws")]
    for n in names:
        if n.lower() == name.lower():
            return n
    close = difflib.get_close_matches(name.lower(), [n.lower() for n in names], 3, 0.4)
    hint = f" Did you mean {' or '.join(repr(n) for n in names if n.lower() in close)}?" if close else ""
    raise Problem(f"There is no saved game named '{name}'.{hint} /games shows them all.")


def _permadeath(p: Path) -> bool:
    with open(p, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        return m.find(b"<permadeathMode>True</permadeathMode>") >= 0


def _copy_name(name: str) -> str:
    """A free name to continue a save of yours, or a turn snapshot, without writing over it."""
    m = TURN_SAVE.fullmatch(name)
    base, tag = (m["base"], f"from turn {m['turn']}") if m else (name, "AI")
    n, out = 1, f"{base} ({tag})"
    while _file(out).exists():
        n += 1
        out = f"{base} ({tag} {n})" if tag == "AI" else f"{base} ({tag}, {n})"
    return out


def back_up_autosaves() -> list[str]:
    """Copy aside the autosaves that are not the AI's, before the game rotates over them."""
    made, done = _index()["autosaves"], []
    for p in SAVES.glob("Autosave*.rws"):
        t = p.stat().st_mtime
        target = BACKUPS / f"{p.stem} {dt.datetime.fromtimestamp(t):%Y-%m-%d %H%M%S}.rws"
        if made.get(p.name) == t or target.exists():
            continue
        BACKUPS.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
        done.append(p.stem)
    return done


def note_autosaves(since: float) -> None:
    """Remember which autosaves the AI's run produced, so they are not backed up later."""
    i = _index()
    new = {p.name: p.stat().st_mtime for p in SAVES.glob("Autosave*.rws") if p.stat().st_mtime >= since}
    if new:
        i["autosaves"].update(new)
        engine.write_json(INDEX, i)


# ---------------------------------------------------------------- is the game ready?

def running() -> bool:
    r = engine.run_hidden(["tasklist", "/FO", "CSV", "/NH", "/FI", "IMAGENAME eq RimWorld*"])
    return "rimworld" in r.lower()


def mod_installed() -> bool:
    try:
        game = knowledge.data_dir().parent
    except FileNotFoundError:
        return True  # can't tell: don't blame the mod
    for folder in (game / "Mods", game.parents[1] / "workshop/content/294100"):
        for about in folder.glob("*/About/About.xml"):
            try:
                if MOD in about.read_text(encoding="utf-8-sig", errors="replace").lower():
                    return True
            except OSError:
                continue
    return False


def diagnose() -> str:
    """Why the game does not answer, in words the player can act on."""
    if not mod_installed():
        return f"The RIMAPI mod is not installed, and the AI needs it to see and control the game. Get it at {MOD_URL}"
    active = active_mods()
    if active and MOD not in active:
        return "The RIMAPI mod is installed but not enabled. In RimWorld: Mods, enable Harmony and RIMAPI, restart."
    if not running():
        return "RimWorld is not open. Open it, or type /open, and wait for the main menu."
    return ("RimWorld is open but RIMAPI is not answering. If it is still starting, wait for the main menu and try "
            "again. If not, restart the game: mods only load at start.")


def ensure_ready() -> str:
    """The game version, or a Problem explaining what is missing."""
    try:
        return str(engine.game("GET", "/api/v1/version", 10)["rim_world_version"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise Problem(diagnose()) from exc


def open_game() -> None:
    os.startfile(STEAM)  # type: ignore[attr-defined]


# ---------------------------------------------------------------- loading, creating, saving

def _post(path: str, body: dict[str, Any], stop: threading.Event, what: str) -> None:
    try:
        engine.interruptible(lambda: engine.game("POST", path, 330, body), stop)
    except httpx.HTTPStatusError as exc:
        raise Problem(f"RimWorld could not {what}: {engine.reason(exc)}") from exc
    except httpx.HTTPError as exc:
        raise Problem(f"RimWorld stopped answering while trying to {what}. Look at the game window for an error.") from exc


def _settled(stop: threading.Event) -> tuple[int, int]:
    """(colonists, day) once the colony is on screen."""
    for _ in range(30):
        if stop.is_set():
            raise engine.Cancelled
        try:
            s = engine.game("GET", "/api/v1/game/state")
            if s.get("program_state") == "Playing" and int(s.get("colonist_count") or 0) > 0:
                return int(s["colonist_count"]), int(s.get("game_tick") or 0) // 60_000
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        time.sleep(1)
    raise Problem("The game loaded but there are no colonists on the map, so there is nothing for the AI to run.")


def _unforbid() -> None:
    """Fresh colonies start with their supplies forbidden."""
    things = engine.game("GET", "/api/v1/map/things?map_id=0", 20)
    ids = [t["thing_id"] for t in things or [] if t.get("is_forbidden")]
    if ids:
        engine.game("POST", "/api/v1/things/set-forbidden", 20, {"thing_ids": ids, "map_id": 0, "forbidden": False})


def _named(data: bytes, title: str) -> bytes:
    """The save with a name for the colony, if the player gave none."""
    found = re.search(rb"<def>Player\w+</def>(\s*)(<name>)?.{0,300}?<loadID>(\d+)</loadID>", data, re.S)
    if not found:
        odd("give the colony a name, so from the fourth day on the game may stop to ask for one")
    if not found or found[2]:
        return data
    name = b"<name>" + escape(title.removesuffix(" (AI)")).encode("utf-8") + b"</name>"
    data = data[:found.end(1)] + name + found[1] + data[found.end(1):]

    def town(home: re.Match[bytes]) -> bytes:
        return home[0] if b"<faction>Faction_" + found[3] + b"</faction>" not in home[0] or b"<namedByPlayer>" in home[0] else (
            home[0].replace(b"</nameInt>", b"</nameInt><namedByPlayer>True</namedByPlayer>", 1))

    return re.sub(rb'<li Class="Settlement">.*?</nameInt>', town, data, flags=re.S)


_odd: list[str] = memory.keep([], "games._odd")  # what could not be done because the saved game looked different


def odd(what: str) -> None:
    """The saved game is not as this harness knows it, maybe from another version of RimWorld: leave it as it is, and say so."""
    if what not in _odd:
        _odd.append(what)
    logger.warning("the saved game looks different: could not %s", what)
    control.report("save_format", what=what)


def oddities() -> list[str]:
    """What could not be done since the last time this was asked."""
    told, _odd[:] = list(_odd), []
    return told


DONE_WITH = ("StandardLetter", "DeathLetter", "NewQuestLetter")  # letters that only tell: the quest stays in its tab
QUEST = re.compile(r"<li>\s*<id>(\d+)</id>((?:(?!<li>\s*<id>).)*)", re.S)  # a quest in the quest manager, up to the next
STACK = re.compile(r"<letterStack>\s*<letters>(.*?)</letters>", re.S)


def tidy_letters(text: str, older: int = 60_000) -> str:
    """Take off the right side of the screen the letters that only tell something and are older than a day, and those of a
    quest that ended, as a player who read them would. They stay in the game's history. Letters that wait for a choice
    stay. `letters.tidy` does the same through the mod, when the mod can."""
    stack, now = STACK.search(text), re.search(r"<ticksGame>(\d+)<", text)
    if not stack or not now:
        return text
    kinds = {i: (kind, int(t or 0)) for kind, i, t in re.findall(
        r'<li Class="([A-Za-z_]+)">\s*<ID>(\d+)</ID>(?:(?!<li Class=).)*?<arrivalTick>(\d+)<', text, re.S)}
    manager = text.find("<questManager>")
    quests = QUEST.findall(text, manager, text.find("</questManager>", manager)) if manager >= 0 else []
    ended = {q for q, body in quests if "<ended>True</ended>" in body}
    about = dict(re.findall(r'<li Class="[A-Za-z_]+">\s*<ID>(\d+)</ID>(?:(?!<li Class=|<ID>).)*?<quest>Quest_(\d+)</quest>', text, re.S))
    gone = [ref for ref, i in re.findall(r"<li>(Letter_(\d+))</li>", stack[1])
            if i in kinds and (kinds[i][0] in DONE_WITH and int(now[1]) - kinds[i][1] > older or about.get(i) in ended)]
    if not gone:
        return text
    kept = re.sub(r"\s*<li>(Letter_\d+)</li>", lambda m: "" if m[1] in gone else m[0], stack[1])
    return text[:stack.start(1)] + kept + text[stack.end(1):]


def peek() -> str:
    """The open game as it would be saved now. Nothing is left on disk."""
    copy = _file(f"peek {LOADING}")
    try:
        engine.game("POST", "/api/v1/game/save", 90, {"file_name": copy.stem, "wait_for_write": True})
        return copy.read_bytes().decode("utf-8")
    finally:
        copy.unlink(missing_ok=True)


def reload(text: str) -> bool:
    """Go on from a changed copy of the open game, paused. Nothing is left on disk.

    A change that left the save unreadable is not loaded: False, and the game goes on as it was."""
    try:
        ET.fromstring(text.encode("utf-8"))
    except ET.ParseError:
        odd("change the saved game, because the change would have damaged it")
        return False
    copy = _file(f"peek {LOADING}")
    try:
        copy.write_bytes(text.encode("utf-8"))
        _post("/api/v1/game/load", {"file_name": copy.stem, "check_version": False, "skip_mod_mismatch": True,
                                    "wait_for_completion": True}, threading.Event(), "load the colony again")
        _settled(threading.Event())
        for _ in range(20):  # it refuses orders for a moment after loading
            try:
                engine.game("POST", "/api/v1/game/speed?speed=0", 3)
                break
            except httpx.HTTPError:
                time.sleep(0.5)
    finally:
        copy.unlink(missing_ok=True)
    return True


@contextmanager
def _prepared(name: str, title: str) -> Iterator[str]:
    """The save to load: the same one, or a passing copy of it with what the AI needs and the mod has no switch for.

    Manual work priorities: with them off, as in any new game, RimWorld ignores the numbers 1 to 4 and reports every job as
    3, so the AI could not decide what each colonist does first. And a name for the colony: without one, from the fourth day
    on, a window asks for it every 1000 ticks and stops the clock in the middle of the turns.
    """
    for left in SAVES.glob(f"*{LOADING}.rws"):  # the app was killed while loading
        left.unlink(missing_ok=True)
    data = _file(name).read_bytes()
    on, off = b"<useWorkPriorities>True</useWorkPriorities>", b"<useWorkPriorities>False</useWorkPriorities>"
    original = data
    if on not in data and off not in data and b"<playSettings>" not in data:
        odd("turn manual work priorities on")
    elif on not in data:
        data = data.replace(off, on, 1) if off in data else data.replace(b"<playSettings>", b"<playSettings>" + on, 1)
    data = _named(data, title)
    if data == original:
        yield name
        return
    copy = _file(f"{name} {LOADING}")
    copy.write_bytes(data)
    try:
        yield copy.stem
    finally:
        copy.unlink(missing_ok=True)


def load(name: str, say: Say, stop: threading.Event) -> Loaded:
    """Load a game for the AI; "" is the test colony."""
    if name:
        name = find(name)
        ours = name in _index()["ours"]
        if not ours and _permadeath(_file(name)):
            raise Problem(f"'{name}' is in commitment mode: the game keeps a single file, so the AI would write over "
                          "yours. Pick another save.")
        say(f"Loading {name}...")
    else:
        ours = False
        if not _file(TEST).exists():
            source = HOME / "RLE/docker/saves" / f"{TEST}.rws"
            if not source.exists():
                raise Problem(f"The test colony is missing ({source}). Pick another game with /games or create one "
                              "with /new.")
            SAVES.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, _file(TEST))
        say("Loading the test colony...")
    with _prepared(name or TEST, name or TEST_TITLE) as file:
        for what in oddities():
            say(f"⚠ The saved game does not look as this harness knows it (another version of RimWorld?), so it could not {what}. "
                "The save was left as it is and the rest works as usual.")
        _post("/api/v1/game/load", {"file_name": file, "check_version": False, "skip_mod_mismatch": True,
                                    "wait_for_completion": True}, stop, f"load '{name or TEST_TITLE}'")
        population, day = _settled(stop)
    engine.pause_game()
    if not name:
        _unforbid()
        target = _copy_name(TEST_TITLE)
        say(f"The AI's progress goes to '{target}'.")
        return Loaded(TEST_TITLE, target, population, day)
    target = name if ours and not TURN_SAVE.fullmatch(name) else _copy_name(name)
    if target != name:
        say(f"'{name}' stays untouched: the AI's progress goes to '{target}'.")
    return Loaded(name, target, population, day)


def create(name: str, storyteller: str, difficulty: str, seed: str, say: Say, stop: threading.Event) -> None:
    """Generate a world, land the colonists and save it as a game of ours."""
    ensure_ready()
    if problem := check_name(name):
        raise Problem(problem)
    say("Creating the world and the map (a minute or two)...")
    _post("/api/v1/game/start", {
        "storyteller_name": storyteller, "difficulty_name": difficulty, "map_size": 250, "permadeath": False,
        "planet_coverage": 0.3, "world_seed": seed, "starting_tile": "auto",
        # 3 is "normal" in the game's own scales; 0 would be a frozen, dry, empty world
        "overall_rainfall": 3, "overall_temperature": 3, "overall_population": 3, "landmark_density": 1,
        "wait_for_completion": True,
    }, stop, "create the game")
    _settled(stop)
    say("Landing the colonists...")
    close_dialogs()
    _run_a_moment(stop)
    engine.pause_game()
    _unforbid()
    save(name)


def _run_a_moment(stop: threading.Event) -> None:
    """Let the colonists land. Right after the map appears the game may still refuse a speed (409): it is busy."""
    for _ in range(30):
        if stop.is_set():
            raise engine.Cancelled
        try:
            engine.game("POST", "/api/v1/game/speed?speed=3")
            break
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
            close_dialogs()
            time.sleep(1)
    else:
        raise Problem("The new colony is there, but the game would not let it run for a moment to land the colonists.")
    time.sleep(8)


def close_dialogs() -> None:
    """Close the welcome letter: it holds the game paused."""
    try:
        engine.game("POST", "/api/v1/ui/window/close", 5, {"force_pause_only": True})
    except (httpx.HTTPError, ValueError):
        pass


def save(name: str, wait: bool = True) -> None:
    """Save the open game under a name of ours."""
    try:
        engine.game("POST", "/api/v1/game/save", 90 if wait else 3, {"file_name": name, "wait_for_write": wait})
    except httpx.HTTPStatusError as exc:
        raise Problem(f"Could not save '{name}': {engine.reason(exc)}") from exc
    except httpx.HTTPError as exc:
        raise Problem(f"Could not save '{name}': RimWorld is not answering.") from exc
    i = _index()
    if name not in i["ours"]:
        i["ours"].append(name)
        engine.write_json(INDEX, i)


# ---------------------------------------------------------------- turn snapshots


def names() -> set[str]:
    return {p.stem for p in SAVES.glob("*.rws")}


def turn_save(base: str, turn: int) -> str:
    """The name of the copy of one game taken at one of its turns."""
    return f"{base} t{turn}"


def snapshot(base: str, turn: int, keep: int) -> None:
    """Keep the save of one game, just written, also under its turn."""
    if keep:
        name = turn_save(base, turn)
        shutil.copy2(_file(base), _file(name))
        i = _index()
        if name not in i["ours"]:
            i["ours"].append(name)
            engine.write_json(INDEX, i)
    trim_turn_saves(base, keep)


def trim_turn_saves(base: str, keep: int) -> int:
    """Delete the oldest snapshots of one game beyond the newest keep; how many went."""
    stale = [p for p in SAVES.glob("*.rws")
             if (m := TURN_SAVE.fullmatch(p.stem)) and m["base"] == base]
    stale.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    gone = stale[keep:]
    for p in gone:
        p.unlink(missing_ok=True)
    if gone:
        names = {p.stem for p in gone}
        i = _index()
        i["ours"] = [n for n in i["ours"] if n not in names]
        engine.write_json(INDEX, i)
    return len(gone)
