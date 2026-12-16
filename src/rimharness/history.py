"""What happened in a run, turn by turn, read from the files it leaves in runs/.

The screen feeds it live and /turns feeds it old runs, so a number seen while playing is the one found later.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rimharness import engine

CHIEF = "colony_chief"
HOUR = 2500  # game ticks
ACTIONS = {
    "work_priority": "work priorities", "blueprint": "build", "room": "build room", "growing_zone": "growing zone",
    "stockpile_zone": "stockpile", "designate_area": "designate", "research_target": "research",
    "time_assignment": "schedule", "bed_rest": "bed rest", "job_assign": "assign job", "give": "give item",
    "demolish": "demolish room", "attack": "attack", "equip": "take weapon", "tame": "tame", "floor": "lay floor in", "furnish": "furnish", "capture": "capture", "prisoner": "prisoner", "unforbid": "unforbid", "rescue": "rescue", "cancel_plan": "cancel plan", "remove_zone": "remove zone", "move_building": "move",
}


def describe(kind: str, params: dict[str, Any], who: str = "") -> str:
    """An order in a few words; `who` is the colonist it is for."""
    what = next((params[k] for k in ("def_name", "item", "lot", "room", "project", "plant_def", "type") if params.get(k)), "")
    if kind == "floor" and params.get("room") and params.get("def_name"):
        what = f"{params['room']}: {params['def_name']}"
    if kind == "prisoner":
        what = f"{params.get('target')}: {params.get('do') or 'recruit'}"
    if kind == "furnish":
        what = f"{params.get('room') or params.get('lot')} as {params.get('as')}"
    if kind == "craft":
        what = f"{what}, keep {params['keep']}" if params.get("keep") is not None else f"{what} x{params.get('count') or 1}"
    return f"{ACTIONS.get(kind, kind)} {what}".strip() + (f" → {who}" if who else "")


def clock(seconds: float) -> str:
    m, s = divmod(max(0, round(seconds)), 60)
    return f"{m // 60}:{m % 60:02}:{s:02}" if m >= 60 else f"{m}:{s:02}"


def amount(n: float) -> str:
    return f"{n / 1e6:.2f}M" if n >= 999_500 else f"{n / 1000:.1f}K" if n >= 1000 else f"{n:.0f}"


@dataclass
class Share:
    """What one agent did in one turn."""

    seconds: float = 0
    read: int = 0  # tokens of the prompts
    wrote: int = 0  # tokens of the answers, thinking included
    summary: str = ""
    answer: str = ""  # as the model wrote it
    failed: str = ""

    def asked(self) -> list[dict[str, Any]]:
        """The actions it proposed."""
        try:
            actions = json.loads(self.answer)["actions"]
            return [a for a in actions if a.get("action_type") not in (None, "no_action")]
        except (ValueError, KeyError, TypeError, AttributeError):
            return []


@dataclass
class Turn:
    number: int
    began: float = 0
    decided: float = 0  # the orders were sent
    released: float = 0  # the game started running
    ran: float = 0
    interrupted: int = 0
    quiet: bool = False  # the chief saw nothing to order
    trouble: list[str] = field(default_factory=list)
    colony: dict[str, Any] = field(default_factory=dict)  # tick, date, people, food, wood when it began
    alerts: list[dict[str, Any]] = field(default_factory=list)  # label, priority, turns, agent, doing
    solved: list[dict[str, Any]] = field(default_factory=list)  # the alerts that were there the turn before
    needs: list[dict[str, Any]] = field(default_factory=list)  # item, need, have, owner of what is ordered
    questions: list[tuple[str, str]] = field(default_factory=list)  # asked the turn before, and where the answer came from
    player: list[str] = field(default_factory=list)  # the player's orders in force
    priorities: list[str] = field(default_factory=list)
    tasks: dict[str, str] = field(default_factory=dict)
    work: dict[str, dict[str, int]] = field(default_factory=dict)
    note: str = ""
    orders: list[dict[str, Any]] = field(default_factory=list)  # action_type, parameters, target, success, error
    score: float = 0
    agents: dict[str, Share] = field(default_factory=dict)

    @property
    def thought(self) -> float:
        return max(0, self.decided - self.began) if self.began else 0

    @property
    def read(self) -> int:
        return sum(a.read for a in self.agents.values())

    @property
    def wrote(self) -> int:
        return sum(a.wrote for a in self.agents.values())

    @property
    def accepted(self) -> int:
        return sum(bool(o["success"]) for o in self.orders)

    def slowest(self) -> str:
        return max(self.agents, key=lambda a: self.agents[a].seconds, default="")


class History:
    def __init__(self) -> None:
        self.turns: list[Turn] = []
        self.about: dict[str, Any] = {}  # game, save, model
        self._thinking = 0.0  # when the current attempt at the turn began

    def turn(self, number: int) -> Turn | None:
        return next((t for t in reversed(self.turns) if t.number == number), None)

    def _turn(self, number: int) -> Turn:
        if (t := self.turn(number)) is None:
            t = Turn(number)
            self.turns.append(t)
        return t

    def hours(self, number: int) -> float:
        """Colony hours from the start of a turn to the start of the next one; 0 if unknown."""
        a, b = self.turn(number), self.turn(number + 1)
        return (b.colony["tick"] - a.colony["tick"]) / HOUR if a and b and "tick" in a.colony and "tick" in b.colony else 0

    def feed(self, e: dict[str, Any]) -> None:
        """Take one line of harness.jsonl or events.jsonl, in the order they happened."""
        if "kind" in e:
            self._report(e["kind"], float(e.get("ts") or 0), e)
        elif "event_type" in e:
            self._event(e["event_type"], float(e.get("timestamp") or 0), e)

    def _report(self, kind: str, ts: float, e: dict[str, Any]) -> None:
        if kind == "thinking":
            if self.turns and self.turns[-1].number != e["turn"] and self.turns[-1].released and not self.turns[-1].ran:
                self.turns[-1].ran = ts - self.turns[-1].released
            t = self._turn(e["turn"])
            t.began, self._thinking = t.began or ts, ts
            t.player = [o["text"] for o in e.get("active") or []]
            return
        if not self.turns:
            return
        t = self.turns[-1]
        if kind == "running":
            t.decided, t.released = t.decided or ts, ts
        elif kind == "paused" and t.released and not t.ran:
            t.ran = ts - t.released
        elif kind == "interrupted":
            t.interrupted += 1
        elif kind == "silent":
            t.trouble.append(f"{e['answered']} of {e['team']} agents answered")
        elif kind == "alarm":
            t.trouble.append(e["reason"])
        elif kind == "questions":
            t.questions = [(a["question"], a["found"]) for a in e.get("asked") or []]
        elif kind == "colony":
            t.colony = {k: v for k, v in e.items() if k not in ("ts", "kind")}
        elif kind == "alerts":
            t.alerts, t.solved = e.get("now") or [], e.get("solved") or []
        elif kind == "supply":
            t.needs = e.get("needs") or []
        elif kind == "goal":
            t.note = e.get("note") or ""
        elif kind == "designated":  # the chief named who answers an alert, while the game ran: its tokens count
            a, usage = t.agents.setdefault(CHIEF, Share()), e.get("usage") or {}
            a.read += int(usage.get("prompt_tokens") or 0)
            a.wrote += int(usage.get("completion_tokens") or 0)
        elif kind in ("chief", "chief_error"):
            a, usage = t.agents.setdefault(CHIEF, Share()), e.get("usage") or {}
            a.seconds = float(e.get("seconds") or ts - self._thinking)
            a.read += int(usage.get("prompt_tokens") or 0)
            a.wrote += int(usage.get("completion_tokens") or 0)
            a.failed = e.get("reason") or ""
            t.quiet = bool(e.get("quiet"))
            t.priorities, t.tasks, t.work = e.get("priorities") or [], e.get("tasks") or {}, e.get("work") or {}

    def _event(self, kind: str, ts: float, e: dict[str, Any]) -> None:
        d = e.get("data") or {}
        if kind not in ("deliberation", "provider_call", "error", "action_exec", "score"):
            return
        t = self._turn(int(e["tick"]) + 1)
        if kind == "action_exec":
            t.orders.append(d)
        elif kind == "score":
            t.score, t.decided = float(d["composite"]), t.decided or ts
        elif e.get("agent"):
            a = t.agents.setdefault(str(e["agent"]), Share())
            if kind == "deliberation":
                a.seconds, a.summary, a.failed = float(d.get("latency_ms") or 0) / 1000, str(d.get("summary") or ""), ""
            elif kind == "provider_call":
                a.read += int(d.get("prompt_tokens") or 0)
                a.wrote += int(d.get("completion_tokens") or 0)
                a.answer = d.get("raw_output") or ""
            else:
                a.failed = str(d.get("error_type") or "error")


def load(folder: Path) -> History:
    """The history of a run, finished or not."""
    h = History()
    try:
        h.about = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    events = [e for f in ("harness.jsonl", "events.jsonl") for e in engine.Tail(folder / f).read()]
    for e in sorted(events, key=lambda e: float(e.get("ts") or e.get("timestamp") or 0)):
        try:
            h.feed(e)
        except (KeyError, TypeError, ValueError):
            continue
    return h


def runs(most: int = 30) -> list[tuple[Path, History]]:
    """The last runs that played something, newest first."""
    folders = sorted((p for p in engine.RUNS.glob("*") if p.is_dir()), reverse=True)[:most] if engine.RUNS.is_dir() else []
    return [(p, h) for p in folders if (h := load(p)).turns]