"""The alerts on the right of the game's screen: what each one means, who answers it and which got solved.

The game explains every alert and says who it is about. The chief used to get the titles alone, and took "Pen needed" for
a prison. Now it reads the whole alert, leaves each one to an agent, and learns next turn whether that solved it.
"""

from __future__ import annotations

import re
from typing import Any

from rimharness import control, memory

RANK = {"critical": 0, "high": 1, "medium": 2}
LONG = (500, 500, 220)  # characters of the explanation, by rank

_now: list[dict[str, Any]] = memory.keep([], "alerts._now")  # label, priority, about, why, turns, agent, doing
_solved: list[dict[str, Any]] = memory.keep([], "alerts._solved")  # since the last turn
_tick: list[int] = memory.keep([], "alerts._tick")  # when it was looked at last


def _key(label: str) -> str:
    """The same for "Colonist needs rescue" and "2 colonists need rescue"."""
    return " ".join(w.rstrip("s") for w in re.findall(r"[a-z]+", re.sub(r"\bx?\d+\b", "", label.lower())))


def _rank(a: dict[str, Any]) -> int:
    return RANK.get(a["priority"].lower(), 2)


def survey(state: Any) -> None:
    """Compare the alerts of the game with the ones of the last turn."""
    if _tick == [state.colony.tick]:  # the same turn thought again
        return
    _tick[:] = [state.colony.tick]
    people = {str(c.colonist_id): f"{c.name} at x={c.position[0]},z={c.position[1]}" for c in state.colonists}
    before = {_key(a["label"]): a for a in _now}
    found: dict[str, dict[str, Any]] = {}
    for a in state.alerts:
        if (key := _key(a.label)) in found:
            continue
        old = before.get(key, {})
        found[key] = {"label": a.label, "priority": a.priority, "why": " ".join(a.explanation.split()),
                      "about": [people.get(str(i), f"number {i}") for i in a.target_ids[:6]],
                      "turns": old.get("turns", 0) + 1, "agent": old.get("agent", ""), "doing": old.get("doing", "")}
    _solved[:] = [a for key, a in before.items() if key not in found]
    _now[:] = sorted(found.values(), key=_rank)


def arrived(state: Any, label: str) -> dict[str, Any]:
    """An alert that came up while the game ran, put with the others so that it can be left to someone. Returns it."""
    key = _key(label)
    if a := next((a for a in _now if _key(a["label"]) == key), None):
        return a
    new = next(({"label": x.label, "priority": x.priority, "why": " ".join(x.explanation.split()),
                 "about": [f"number {i}" for i in x.target_ids[:6]]} for x in getattr(state, "alerts", None) or []
                if _key(x.label) == key), {"label": label, "priority": "Critical", "why": "", "about": []})
    _now.append(entry := new | {"turns": 1, "agent": "", "doing": ""})
    _now.sort(key=_rank)
    return entry


def say(a: dict[str, Any]) -> str:
    return _say(a)


def _say(a: dict[str, Any]) -> str:
    said = f"{a['label']}: {a['why'][:LONG[_rank(a)]]}"
    return said + (f" It is about {', '.join(a['about'])}." if a["about"] else "")


def text() -> str:
    """Every alert, for the chief."""
    parts = []
    if _now:
        parts.append("ALERTS OF THE GAME, the most urgent first. Leave every critical and high one to an agent:\n" + "\n".join(
            f"- [{a['priority']}{'' if a['turns'] < 2 else ', turn ' + str(a['turns']) + ' with it'}] {_say(a)}"
            + (f" You left it to {a['agent']}: {a['doing']}. It is still there: see whether that is on its way or needs another approach."
               if a["turns"] > 1 and a["agent"] else "") for a in _now))
    if _solved:
        parts.append("ALERTS SOLVED since the last turn: " + ", ".join(a["label"] for a in _solved) + ".")
    return "\n\n".join(parts)


def adopt(answers: Any, team: set[str]) -> None:
    """Take who answers each alert from the chief, and report how they are."""
    for x in answers if isinstance(answers, list) else []:
        if not isinstance(x, dict) or str(x.get("agent")) not in team:
            continue
        key = _key(str(x.get("alert") or ""))
        if a := next((a for a in _now if key and (key == _key(a["label"]) or key in _key(a["label"]))), None):
            a.update(agent=str(x["agent"]), doing=" ".join(str(x.get("doing") or "").split())[:250])
    publish()


def publish() -> None:
    keep = ("label", "priority", "turns", "agent", "doing")
    control.report("alerts", now=[{k: a[k] for k in keep} for a in _now], solved=[{k: a[k] for k in keep} for a in _solved])


def owner(label: str) -> str:
    """The agent the chief left this alert to, if any."""
    key = _key(label)
    return next((a["agent"] for a in _now if key and _key(a["label"]) == key and a["agent"]), "")


def task(role: str) -> str:
    """The alerts that the chief left to an agent this turn."""
    mine = [a for a in _now if a["agent"] == role]
    return ("ALERTS YOU ANSWER this turn. The game takes each one away when it is really solved:\n"
            + "\n".join(f"- {_say(a)}" + (f" The chief says: {a['doing']}" if a["doing"] else "") for a in mine)) if mine else ""
