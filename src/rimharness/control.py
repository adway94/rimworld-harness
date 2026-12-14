"""RLE side of the player control: takes queued orders, interrupts a turn, pauses between turns.

The app writes control.json and RLE only reads it; RLE reports back through harness.jsonl.
  control.json: {"paused": bool, "push": int, "orders": [{"id": int, "text": str}]}
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

ORDER_TURNS = 3  # turns an order stays in front of the agents
POLL_S = 0.25
_taken: set[int] = set()
_active: list[dict[str, Any]] = []
_push = 0
_last: dict[str, Any] = {}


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


def _report(kind: str, **data: Any) -> None:
    folder = os.environ.get("RIMHARNESS_RUN_DIR")
    if folder:
        with open(Path(folder) / "harness.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "kind": kind, **data}, ensure_ascii=False) + "\n")


def _pushed() -> bool:
    return int(_read().get("push", 0)) > _push


def _take_orders() -> None:
    new = [o for o in _read().get("orders", []) if o.get("id") not in _taken]
    for o in new:
        _taken.add(o["id"])
        _active.append({"id": o["id"], "text": str(o["text"])[:1000], "left": ORDER_TURNS})
    if new:
        _report("taken", ids=[o["id"] for o in new])


def orders() -> list[str]:
    """Orders in force, newest first."""
    return [a["text"] for a in reversed(_active)]


async def turn(think: Callable[[], Awaitable[Any]], number: int) -> Any:
    """Run one turn. A push cancels it and thinks again with the new orders."""
    global _push
    for a in _active:
        a["left"] -= 1
    _active[:] = [a for a in _active if a["left"] > 0]
    while True:
        _push = int(_read().get("push", 0))
        _take_orders()
        _report("thinking", turn=number + 1, active=[{"text": a["text"], "left": a["left"]} for a in _active])
        task = asyncio.ensure_future(think())
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=POLL_S)
                if not task.done() and _pushed():
                    break
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task.done():
            return task.result()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        _report("interrupted", turn=number + 1)


async def wait(seconds: float, pause_game: Callable[[], Awaitable[Any]]) -> None:
    """The game runs between turns. A push cuts the wait short; a pause holds it."""
    _report("running", seconds=seconds)
    end = time.monotonic() + seconds
    while time.monotonic() < end and not _read().get("paused") and not _pushed():
        await asyncio.sleep(POLL_S)
    if _read().get("paused"):
        await pause_game()
        _report("paused")
        while _read().get("paused"):
            await asyncio.sleep(POLL_S)
        _report("resumed")
