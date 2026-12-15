"""RLE side of the player control: takes the player's orders, interrupts a turn, pauses between turns.

The app writes control.json and RLE only reads it; RLE reports back through harness.jsonl.
  control.json: {"paused": bool, "resumes": int, "push": int, "orders": [{"id": int, "text": str, "mode": str}]}

Order modes, same names as Hermes Agent:
  queue      waits for the next turn
  steer      joins the turn being thought without discarding any work; if some agents had already
             started, the next turn begins right away so they get it too
  interrupt  cancels the turn, drops the orders in force and thinks again with this one
A push takes the whole queue now: it cancels the turn but keeps the orders in force.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from rimharness import memory

ORDER_TURNS = 3  # turns an order stays in front of the agents
POLL_S = 0.25
ALARM_S = 2  # between looks at the colony while the game runs
RETRY_S = (5, 10, 20, 40, 60)  # waits when no agent answers; the last one repeats
_taken: set[int] = memory.keep(set(), "control._taken")
_active: list[dict[str, Any]] = memory.keep([], "control._active")
_started: set[str] = memory.keep(set(), "control._started")  # agents whose prompt for this turn is already written
_push = 0
_hurry = False  # a steered order missed some agents: do not wait for the next turn
_last: dict[str, Any] = memory.keep({}, "control._last")
_number = memory.keep([0], "control._number")  # the turn being thought or played
KEEP = 5  # turns whose prompts stay in the run folder, for /prompt


def _read() -> dict[str, Any]:
    global _last
    folder = os.environ.get("RIMHARNESS_RUN_DIR")
    if folder:
        try:
            d = json.loads((Path(folder) / "control.json").read_text(encoding="utf-8"))
            if isinstance(d, dict):
                _last = d
        except (OSError, ValueError):
            pass  # being replaced right now: the last good read stands
    return _last


def report(kind: str, **data: Any) -> None:
    folder = os.environ.get("RIMHARNESS_RUN_DIR")
    if folder:
        with open(Path(folder) / "harness.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "kind": kind, **data}, ensure_ascii=False) + "\n")


def keep(role: str, messages: Any, alarm: bool = False) -> None:
    """Write down the whole prompt of an agent, for /prompt. Only the last turns stay."""
    folder = os.environ.get("RIMHARNESS_RUN_DIR")
    if not folder or not _number[0]:
        return
    prompts = Path(folder) / "prompts"
    turn = prompts / f"t{_number[0]}"
    turn.mkdir(parents=True, exist_ok=True)
    def part(m: Any) -> str:  # the SDK sends ChatMessage objects; the rounds of tools, plain dicts
        get = m.get if isinstance(m, dict) else lambda k, d=None: getattr(m, k, d)
        role = get("role", "?")
        return f"=== {str(getattr(role, 'value', role)).upper()} ===\n{get('content') or ''}"

    text = "\n\n".join(part(m) for m in messages)
    (turn / f"{role}{'-alarm' if alarm else ''}.txt").write_text(text, encoding="utf-8")
    for old in prompts.glob("t*"):
        if old.name[1:].isdigit() and int(old.name[1:]) <= _number[0] - KEEP:
            for f in old.iterdir():
                f.unlink()
            old.rmdir()


def interval(default: float) -> float:
    """Seconds the game runs between turns: the player can change them while the game runs."""
    try:
        return float(_read().get("interval") or default)
    except (TypeError, ValueError):
        return default


def _pushed() -> bool:
    return int(_read().get("push", 0)) > _push


def _new(*modes: str) -> list[dict[str, Any]]:
    """Orders not taken yet, optionally only those in the given modes."""
    return [o for o in _read().get("orders", [])
            if o.get("id") not in _taken and (not modes or o.get("mode", "queue") in modes)]


def _take(new: list[dict[str, Any]], late: bool = False) -> None:
    if not new:
        return
    interrupts = [o for o in new if o.get("mode") == "interrupt"]
    dropped: list[str] = []
    if interrupts:  # the last one wins over everything before it, except what was queued on purpose
        dropped = [a["text"] for a in _active] + [o["text"] for o in interrupts[:-1]]
        _active.clear()
    for o in new:
        _taken.add(o["id"])
        if o not in interrupts[:-1]:
            _active.append({"id": o["id"], "text": str(o["text"])[:1000], "left": ORDER_TURNS + late})
    report("taken", ids=[o["id"] for o in new], dropped=dropped, late=late, active=_in_force())


def _in_force() -> list[dict[str, Any]]:
    return [{"text": a["text"], "left": a["left"]} for a in _active]


def orders(role: str = "") -> list[str]:
    """Orders in force, newest first. Called when the prompt of an agent is written."""
    if role:
        _started.add(role)
    return [a["text"] for a in reversed(_active)]


async def turn(think: Callable[[], Awaitable[Any]], number: int) -> Any:
    """Run one turn, letting the player steer it or make it start over.

    A failed turn is never played; the game stays paused. If no agent answers (server down, the computer slept)
    it is tried again until one does. If less than half of them do, it is tried once more and then held until the
    player decides.
    """
    global _push, _hurry
    for a in _active:
        a["left"] -= 1
    _active[:] = [a for a in _active if a["left"] > 0]
    incoming, silent, partial = _new(), 0, 0
    while True:
        _push, _hurry = int(_read().get("push", 0)), False
        _number[0] = number + 1
        _started.clear()
        _take(incoming)
        report("thinking", turn=number + 1, active=_in_force())
        task = asyncio.ensure_future(think())
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=POLL_S)
                if task.done() or _pushed() or _new("interrupt"):
                    break
                if steered := _new("steer"):
                    late = bool(_started - {"map_analyst", "colony_chief"})
                    _hurry = _hurry or late
                    _take(steered, late)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task.done():
            result = task.result()
            plans = getattr(result, "proposals", None)
            if plans is None or (plans and 2 * len(plans) >= len(_started)):
                return result
            who = {"answered": len(plans), "team": len(_started), "missing": sorted(_started - {p.role for p in plans})}
            if plans and partial:
                await _hold(number, who)
                incoming, partial = _new(), 0
                continue
            seconds = RETRY_S[0 if plans else min(silent, len(RETRY_S) - 1)]
            silent, partial = silent + (not plans), partial + bool(plans)
            report("silent", turn=number + 1, seconds=seconds, **who)
            end = time.monotonic() + seconds
            while time.monotonic() < end and not _pushed() and not _new("interrupt", "steer"):
                await asyncio.sleep(POLL_S)
            incoming = _new() if _pushed() else _new("interrupt", "steer")
            continue
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        report("interrupted", turn=number + 1)
        incoming = _new() if _pushed() else _new("interrupt", "steer")


async def _hold(number: int, who: dict[str, Any]) -> None:
    """Wait for the player to resume, push or interrupt. Resuming is a count: a quick one can't be missed."""
    before = int(_read().get("resumes", 0))
    report("held", turn=number + 1, **who)
    while int(_read().get("resumes", 0)) == before and not _pushed() and not _new("interrupt"):
        await asyncio.sleep(POLL_S)
    report("resumed")


async def wait(seconds: float, pause_game: Callable[[], Awaitable[Any]], alarm: Callable[[], str] | None = None,
               answer: Callable[[str], Awaitable[bool]] | None = None) -> None:
    """The game runs between turns. Anything but a queued order cuts the wait; a pause holds it.

    An alarm is answered by `answer` with the game paused, and the turn goes on with its time; one it cannot answer ends it."""
    report("running", seconds=0 if _hurry else seconds)
    end = time.monotonic() + (0 if _hurry else seconds)
    look = time.monotonic() + ALARM_S
    while (time.monotonic() < end and not _read().get("paused") and not _pushed()
           and not _new("interrupt", "steer")):
        await asyncio.sleep(POLL_S)
        if alarm and time.monotonic() >= look:
            if reason := await asyncio.to_thread(alarm):
                report("alarm", reason=reason)
                began = time.monotonic()
                if not (answer and await answer(reason)):
                    break
                end += time.monotonic() - began  # the game stood still meanwhile: it still gets its time
            look = time.monotonic() + ALARM_S
    if _read().get("paused"):
        await pause_game()
        report("paused")
        while _read().get("paused"):
            await asyncio.sleep(POLL_S)
        report("resumed")
