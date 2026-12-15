"""Engine: settings, model servers, the game and the RLE process."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any, TypeVar

import httpx

from rimharness import DATA, HOME, agents, knowledge, models
from rimharness.models import Problem, Server

T = TypeVar("T")
CONFIG = DATA / "config.json"
RUNS = HOME / "runs"
GAME = os.environ.get("RIMAPI_URL", "http://127.0.0.1:8765")  # "localhost" costs 2 s per connection on Windows
PREFS = Path.home() / "AppData/LocalLow/Ludeon Studios/RimWorld by Ludeon Studios/Config/Prefs.xml"
NO_WINDOW = subprocess.CREATE_NO_WINDOW
DEFAULTS: dict[str, Any] = {
    "server": "llama-cpp",  # servers and per-model settings live in models.toml
    "model": "",
    "game": "",  # name of the save to play; "" is the test colony
    "turns": 0,  # 0 = until the colony wins or dies
    "interval": 180,  # seconds the game runs between turns; the AI takes about as long to think one
    "mode": "queue",  # what Enter does with an order: queue, steer or interrupt
    "language": "",  # what the AI writes in; "" is the language of the game
    "save_keep": 10,  # copies of the last turns to go back to; 0 = none. The game itself is saved every turn
    "wiki": True,  # look up in the RimWorld wiki what the game's data and the guides do not answer
    # stock worth keeping per colonist, as a hint for the agents: "meals", "medicine" or any def name
    "reserve": {"meals": 4, "medicine": 3, "WoodLog": 40, "Steel": 40, "ComponentIndustrial": 2},
}


class Cancelled(Exception):
    """The player stopped the run while it was getting ready."""


def load_config() -> dict[str, Any]:
    try:
        saved = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    models.create(saved)
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def write_json(p: Path, data: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for i in range(20):  # Windows refuses while someone is reading it
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.02)


def interruptible(fn: Callable[[], T], stop: threading.Event) -> T:
    """Run a slow call so that closing the app never has to wait for it."""
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc

    t = threading.Thread(target=work, daemon=True)
    t.start()
    while t.is_alive():
        if stop.is_set():
            raise Cancelled
        t.join(0.2)
    if "error" in box:
        raise box["error"]
    return box["value"]


# ---------------------------------------------------------------- game

def game_language() -> str:
    """The language RimWorld is set to, as a model knows it."""
    try:
        name = re.search(r"<langFolderName>([^<(]+)", PREFS.read_text(encoding="utf-8-sig"))
    except OSError:
        name = None
    plain = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name[1].strip()) if name else "English"
    return {"Spanish Latin": "Latin American Spanish", "Portuguese Brazilian": "Brazilian Portuguese"}.get(plain, plain)


def language(config: dict[str, Any] | None = None) -> str:
    """What the AI writes in, whatever language the player speaks to it. The same as the game unless the player chose:
    names of things then match the screen, the game's data and the wiki."""
    return os.environ.get("RIMHARNESS_LANGUAGE") or (config or load_config())["language"] or game_language()


def run_hidden(command: list[str]) -> str:
    return subprocess.run(command, capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
                          creationflags=NO_WINDOW).stdout


def reason(exc: httpx.HTTPStatusError) -> str:
    """The game's own explanation for a refused request."""
    try:
        d = exc.response.json()
        return "; ".join(map(str, d.get("errors") or [])) or str(d.get("message") or d)[:300]
    except (ValueError, AttributeError):
        return f"HTTP {exc.response.status_code}"


def game(method: str, path: str, timeout: float = 4, body: dict[str, Any] | None = None) -> Any:
    r = httpx.request(method, GAME + path, timeout=timeout, trust_env=False, json=body)
    r.raise_for_status()
    return r.json().get("data")


def game_full(method: str, path: str, timeout: float = 4, body: dict[str, Any] | None = None) -> Any:
    """The whole answer, with the game's warnings."""
    r = httpx.request(method, GAME + path, timeout=timeout, trust_env=False, json=body)
    r.raise_for_status()
    return r.json()


_routes: set[str] = set()  # what the installed RIMAPI serves, once it answered


def offers(path: str) -> bool:
    """Whether the installed RIMAPI serves this route. Newer versions hand items over, set beds and prisoners and dismiss
    letters; with an older one the harness keeps its slower ways."""
    if not _routes:
        try:
            listed = (game("GET", "/api/v1/dev/endpoints", 10) or {}).get("endpoints") or []
            _routes.update({str(e.get("path")) for e in listed if isinstance(e, dict)} or {"-"})
        except httpx.HTTPStatusError:
            _routes.add("-")  # it answered without a list: an old version
        except (httpx.HTTPError, ValueError, AttributeError):
            return False  # not up yet: ask again later
    return path in _routes


def pause_game() -> None:
    try:
        game("POST", "/api/v1/game/speed?speed=0", 3)
    except (httpx.HTTPError, ValueError):
        pass


# ---------------------------------------------------------------- models

def _connect(command: tuple[str, ...]) -> None:
    """Start e.g. an SSH tunnel outside our job, so it outlives this window."""
    for flags in (NO_WINDOW | subprocess.CREATE_BREAKAWAY_FROM_JOB, NO_WINDOW):
        try:
            subprocess.run([os.path.expandvars(x) for x in command], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, creationflags=flags)
            return
        except subprocess.TimeoutExpired:
            return
        except OSError:
            continue


def list_models(servers: dict[str, Server]) -> dict[str, list[tuple[str, str]]]:
    """{server: [(model, status)]}; an unreachable server gives an empty list. Loads nothing."""
    out: dict[str, list[tuple[str, str]]] = {}
    for name, srv in servers.items():
        out[name] = []
        for attempt in range(5):
            try:
                r = httpx.get(f"{srv.url}/models", timeout=5, trust_env=False, headers=srv.headers())
                r.raise_for_status()
                for m in r.json().get("data") or []:
                    status = m.get("status")
                    out[name].append((m["id"], str(status.get("value") or "") if isinstance(status, dict) else ""))
                break
            except Problem:  # no API key: /play explains it when the server is chosen
                break
            except (httpx.HTTPError, ValueError, KeyError):
                if not srv.connect:
                    break
                if not attempt:
                    _connect(srv.connect)
                time.sleep(attempt)  # a tunnel needs a moment to come up
    return out


def free_slots(url: str, model: str) -> tuple[int, int] | None:
    """(total, free) for llama.cpp, directly or behind llama-swap; None if the server won't say."""
    root = url.removesuffix("/v1")
    for base in (f"{root}/upstream/{model}", root):
        try:
            total = int(httpx.get(f"{base}/props", timeout=8, trust_env=False).json()["total_slots"])
            slots = httpx.get(f"{base}/slots", timeout=8, trust_env=False).json()
            return total, total - sum(bool(s["is_processing"]) for s in slots)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            continue
    return None


def ask(cfg: dict[str, Any], messages: list[dict[str, str]]) -> str:
    known = models.load()
    srv, own = known.server(cfg["server"]), known.settings(cfg["model"])
    r = httpx.post(f"{srv.url}/chat/completions", timeout=own["agent_timeout"], trust_env=False, headers=srv.headers(),
                   json={"model": cfg["model"], "messages": messages, "max_tokens": own["max_tokens"],
                         **own["request"]})
    r.raise_for_status()
    return str(r.json()["choices"][0]["message"].get("content") or "").split("</think>")[-1].strip()


def keep_awake(on: bool) -> None:
    """A computer that falls asleep during a run loses the connection to the model. Always call it from one thread."""
    ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x1 | 0x2 if on else 0))  # system and display


# ---------------------------------------------------------------- tying RLE to this window

class _Basic(ctypes.Structure):
    _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", wintypes.DWORD),
                ("f", ctypes.c_size_t), ("g", wintypes.DWORD), ("h", wintypes.DWORD)]


class _Extended(ctypes.Structure):
    _fields_ = [("Basic", _Basic), ("Io", ctypes.c_uint64 * 6), ("m", ctypes.c_size_t * 4)]


_keep: list[Any] = []  # the job and the handler must live as long as the process


def tie_to_window(on_close: Callable[[], None]) -> None:
    """If this process dies, Windows kills RLE too. Closing the window also calls on_close."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job, info = k.CreateJobObjectW(None, None), _Extended()
    info.Basic.LimitFlags = 0x2000 | 0x0800  # KILL_ON_JOB_CLOSE | BREAKAWAY_OK
    if not (job and k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            and k.AssignProcessToJobObject(job, k.GetCurrentProcess())):
        raise OSError(ctypes.get_last_error(), "could not tie RLE to this window")

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    def handler(event: int) -> bool:
        if event in (2, 5, 6):  # window closed, log off, shutdown
            on_close()
            return True
        return False

    k.SetConsoleCtrlHandler(handler, True)
    _keep.extend((job, handler))


class Run:
    """One RLE run: its process and its files."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = dict(cfg)
        self.dir = RUNS / time.strftime("%Y%m%d-%H%M%S")
        self.proc: subprocess.Popen[bytes] | None = None
        self.stopped = threading.Event()
        self._log: Any = None

    def prepare_model(self, say: Callable[[str], None]) -> int:
        """Load the model and return how many agents can think at once."""
        c, known = self.cfg, models.load()
        srv, own = known.server(c["server"]), known.settings(c["model"])
        srv.key()  # fail now if it is missing
        if not knowledge.ready():
            say("Reading the game's data files (first time only)...")
            try:
                knowledge.build()
            except OSError as exc:
                say(f"No game knowledge: {exc}")
        ids = [m for m, _ in list_models({srv.name: srv})[srv.name]]
        if not ids:
            raise Problem(f"Can't reach {srv.name} ({srv.url}), or it has no models. Is it on?")
        if c["model"] not in ids:
            raise Problem(f"{c['server']} has no model named '{c['model']}'. Pick one with /model.")
        say(f"Loading {c['model']} (can take minutes if the server has another model loaded)...")

        def warm_up() -> None:
            httpx.post(f"{srv.url}/chat/completions", timeout=1200, trust_env=False, headers=srv.headers(), json={
                "model": c["model"], "max_tokens": 8, "messages": [{"role": "user", "content": "OK"}],
            }).raise_for_status()

        try:
            interruptible(warm_up, self.stopped)
        except httpx.HTTPError as exc:
            raise Problem(f"The model did not answer: {exc}") from exc
        n = own["parallel"]
        if n <= 0:
            team = sum(a.enabled for a in agents.load())
            slots = None if srv.api_key_env else free_slots(srv.url, c["model"])
            n = max(1, min(team, slots[1])) if slots else team if srv.api_key_env else 1
        say(f"Agents thinking at once: {n}")
        return n

    def start(self, parallel: int, population: int, day: int) -> None:
        """Start RLE on the colony that is already open in the game."""
        c, known = self.cfg, models.load()
        srv, own = known.server(c["server"]), known.settings(c["model"])
        self.dir.mkdir(parents=True, exist_ok=True)
        scenario = self.dir / "scenario.yaml"  # JSON is valid YAML
        write_json(scenario, {
            "name": "Colony", "description": "Run the player's colony.", "difficulty": "player",
            "expected_duration_days": day + 30, "initial_population": population, "victory_conditions": [],
            "failure_conditions": [{"metric": "all_colonists_dead", "operator": "==", "value": 1}],
        })
        args = [str(scenario), "--harness", "felix", "--provider", "openai", "--base-url", srv.url,
                "--model", c["model"], "--tick-interval", str(c["interval"]), "--camera-director",
                "--output", str(self.dir),
                "--harness-opt", f"parallel={'true' if parallel > 1 else 'false'}",
                "--harness-opt", f"role_timeout_s={own['agent_timeout']}",
                # RLE would look the model up on OpenRouter to estimate a cost nobody sees
                "--prompt-price-per-mtok", "0", "--completion-price-per-mtok", "0"]
        if own["no_think"]:
            args.append("--no-think")
        if own["request"]:
            args += ["--harness-opt", f"provider_kwargs={json.dumps({'extra_body': own['request']})}"]
        args += ["--ticks", str(c["turns"])] if int(c["turns"]) > 0 else ["--until-death"]
        env = {**os.environ, "PYTHONUTF8": "1", "RIMHARNESS_SRC": str(HOME / "src"),
               "RIMHARNESS_DATA": str(DATA), "RIMHARNESS_RUN_DIR": str(self.dir),
               "RIMHARNESS_LANGUAGE": language(c), "RIMAPI_URL": GAME,
               "RLE_MAX_PARALLEL": str(parallel), "RLE_MAX_TOKENS": str(own["max_tokens"]),
               "RLE_REQUEST_TIMEOUT_S": str(own["agent_timeout"]),
               # always replaced, so a key of yours for another service never reaches this server
               "OPENAI_API_KEY": srv.key() or "local"}
        self._log = open(self.dir / "rle.log", "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, r"scripts\run_scenario.py", *args], cwd=HOME / "RLE", env=env, stdout=self._log,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        """Kill the AI and leave the game paused."""
        self.stopped.set()
        if self.proc is not None:
            if self.proc.poll() is None:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True,
                               creationflags=NO_WINDOW)
            pause_game()
        if self._log:
            self._log.close()
            self._log = None

    def log_tail(self, n: int = 12) -> str:
        try:
            return "\n".join((self.dir / "rle.log").read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
        except OSError:
            return ""


def another_run() -> bool:
    return run_hidden([
        "powershell", "-NoProfile", "-Command",
        "@(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match "
        "'run_scenario\\.py' }).Count"]).strip() not in ("", "0")


class Tail:
    """A .jsonl file another process keeps writing: each call returns only what is new."""

    def __init__(self, p: Path) -> None:
        self.p, self.pos, self.rest = p, 0, b""

    def read(self) -> list[dict[str, Any]]:
        try:
            with open(self.p, "rb") as f:
                f.seek(self.pos)
                b = f.read()
        except OSError:
            return []
        self.pos += len(b)
        *lines, self.rest = (self.rest + b).split(b"\n")
        out = []
        for x in lines:
            try:
                out.append(json.loads(x))
            except ValueError:
                continue
        return out
