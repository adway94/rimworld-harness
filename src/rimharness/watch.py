"""Notices trouble: ends a running turn when something happens, and tells the team who is attacking.

Three sources. The game announces its letters and messages as they come. Between turns the health, hunger and alerts of
the colony are compared with how the turn began. And before the agents think, the wounds and the letters say who the
attackers are: the mod counts only human enemies, so a mad squirrel could kill three people with "0 enemies" on every prompt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

import httpx

from rimharness import engine, knowledge, memory

logger = logging.getLogger("rimharness")
SERIOUS = ("critical",)  # alerts that end a turn; low food or a bad mood can wait for the next one
HURT = 0.15  # of their health, lost since the turn began
HUNGRY = 0.12  # of a full stomach
URGENT = ("ThreatBig", "ThreatSmall", "Death", "PawnDeath")  # kinds of letters and messages that end the turn
AGAIN = 3  # turns before the same news ends a turn again
NEAR = 12  # cells around a letter's target where the rest of its group is
FRESH = 10_000  # game ticks, 4 hours: older wounds do not say who attacks now
DOWN = 0.3  # health under which one that stays where it was has fallen; the mod does not tell
STILL = 300  # ticks
FORGET = 60_000  # ticks without new signs after which an attacker is not one any more

_before: dict[str, Any] = memory.keep({}, "watch._before")
_events: deque[tuple[str, dict[str, Any]]] = memory.keep(deque(maxlen=300), "watch._events")
_power: dict[str, float] = memory.keep({}, "watch._power")  # damage per second of each weapon, by def name
_news: list[str] = memory.keep([], "watch._news")  # what happened since the last turn was thought
_told: list[str] = memory.keep([], "watch._told")  # the same, as this turn's prompts say it
_said: dict[str, int] = memory.keep({}, "watch._said")  # what ended a turn, and which
_turn = memory.keep([0], "watch._turn")
_targets: list[tuple[str, tuple[int, int]]] = memory.keep([], "watch._targets")  # (kind, place) that the threats announced pointed at
_attackers: dict[int, dict[str, Any]] = memory.keep({}, "watch._attackers")
_kinds: dict[int, dict[str, Any]] = memory.keep({}, "watch._kinds")  # what each creature is; it never changes
_drafted: dict[int, int] = memory.keep({}, "watch._drafted")  # tick each colonist was first seen drafted, while they stay so
_tick = memory.keep([0], "watch._tick")  # the tick of the last look
HOUR = 2500  # ticks
_people: list[dict[str, Any]] = memory.keep([], "watch._people")
_weapons: list[dict[str, Any]] = memory.keep([], "watch._weapons")  # lying around
_listening: list[threading.Thread] = memory.keep([], "watch._listening")
_alarm: dict[str, Any] = memory.keep({}, "watch._alarm")  # what the last alarm was about: kind, who, the alert
_faced: set[int] = memory.keep(set(), "watch._faced")  # attackers that the agents who fight were already told about
_answering: dict[str, Any] = memory.keep({}, "watch._answering")  # the alarm answered right now, while the turn goes on
FIGHTING = ("AttackMelee", "AttackStatic", "Wait_Combat")  # jobs of somebody already in the fight
CRITICAL = "Critical alert: "  # a message the game sends with a critical alert, as if it were a threat
strangers: dict[str, tuple[int, str]] = memory.keep({}, "watch.strangers")  # people that a calm letter was about: when, and its title. Some are wild


# ---------------------------------------------------------------- what the game announces

def _listen() -> None:
    while True:
        try:
            with httpx.stream("GET", f"{engine.GAME}/api/v1/events", timeout=httpx.Timeout(10, read=None), trust_env=False) as r:
                kind = ""
                for line in r.iter_lines():
                    if line.startswith("event:"):
                        kind = line[6:].strip()
                    elif line.startswith("data:") and kind in ("letter_received", "message_received", "pawn_killed"):
                        _events.append((kind, json.loads(line[5:])))
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(5)


def _plain(text: Any) -> str:
    return " ".join(re.sub(r"<[^>]*>", "", str(text or "")).split())


def _hear() -> str:
    """Take what the game announced. Returns what cannot wait, if anything."""
    urgent = ""
    while _events:
        kind, data = _events.popleft()
        if kind == "pawn_killed":
            _attackers.pop(int((data.get("pawn") or {}).get("id") or 0), None)
            continue
        said = data.get("letter") or data.get("message") or {}
        sort, text = str(said.get("def")), _plain(said.get("label") or said.get("text"))
        if not text or sort in ("SilentInput", "RejectInput", "CautionInput"):
            continue
        target = data.get("targets") or {}
        place = re.findall(r"-?\d+", str(target.get("primaryPos") or ""))
        at = (int(place[0]), int(place[2])) if len(place) == 3 else None
        who = _plain(target.get("primaryLabel"))
        line = text + (f" ({who})" if who and who.split(",")[0].lower() not in text.lower() else "") + (
            f" at x={at[0]},z={at[1]}" if at else "")
        if line not in _news:
            _news.append(line)
        if sort == "NeutralEvent" and target.get("primaryDefName") == "Human" and who:
            strangers[who.split(",")[0]] = (int(data.get("ticks") or 0), text)
        if sort in ("ThreatBig", "ThreatSmall") and at and target.get("primaryDefName"):
            _targets.append((str(target["primaryDefName"]), at))
        alert = text.removeprefix(CRITICAL) if text.startswith(CRITICAL) else ""  # the same as the alert on the screen
        if sort in URGENT and _new(alert or f"{text} {who}") and not urgent:
            urgent = line
            _alarm.update(kind="alert" if alert else "threat" if sort.startswith("Threat") else "death", who=who, alert=alert)
    return urgent


def _new(what: str) -> bool:
    """Whether it did not end a turn lately. A fight goes on for turns: its first news is enough."""
    if what in _said and _turn[0] - _said[what] < AGAIN:
        return False
    _said[what] = _turn[0]
    return True


# ---------------------------------------------------------------- while the game runs

def _now() -> dict[str, Any]:
    people = {str(c["name"]): c for c in engine.game("GET", "/api/v1/colonists", 10) or []}
    alerts = engine.game("GET", "/api/v1/ui/alerts?map_id=0", 10) or []
    return {"health": {n: float(c.get("health", 1)) for n, c in people.items()},
            "hungry": {n for n, c in people.items() if float(c.get("hunger", 1)) < HUNGRY},
            "alerts": {str(a.get("label")) for a in alerts if str(a.get("priority")).lower() in SERIOUS}}


def start() -> None:
    """The game is about to run: remember how things are."""
    _turn[0] += 1
    _before.clear()
    try:
        _before.update(_now())
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass  # without a first look only the game's own announcements count


def trouble() -> str:
    """What went wrong since the turn started running, or nothing."""
    if heard := _hear():
        return heard
    if not _before:
        return ""
    try:
        now = _now()
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return ""
    if gone := _before["health"].keys() - now["health"].keys():
        _alarm.update(kind="gone", who=", ".join(sorted(gone)), alert="")
        return f"{', '.join(sorted(gone))} is no longer with the colony"
    for name, health in now["health"].items():
        if health < _before["health"].get(name, 1) - HURT and _new(f"{name} is hurt"):
            _alarm.update(kind="hurt", who=name, alert="")
            return f"{name} is hurt"
    for name in sorted(now["hungry"] - _before["hungry"]):
        if _new(f"{name} is urgently hungry"):  # the game's own words; starving comes later, at an empty stomach
            _alarm.update(kind="starving", who=name, alert="")
            return f"{name} is urgently hungry"
    if alert := next((a for a in sorted(now["alerts"] - _before["alerts"]) if _new(a)), ""):
        _alarm.update(kind="alert", who="", alert=alert)
    return alert


# ---------------------------------------------------------------- answering an alarm while the turn goes on

def answers(team: list[Any], owner: Callable[[str], str]) -> list[str] | None:
    """Who answers the last alarm with the game paused, the turn going on. Asked after a fresh look (`survey`).

    `team` has each agent's name and actions; `owner` says which agent the chief left a game alert to. An empty list:
    it is already in hand. None: it concerns the whole colony, and the turn ends so that everybody thinks again."""
    def able(*actions: str) -> list[str]:
        return [a.name for a in team if a.actions & set(actions)]

    kind, standing = _alarm.get("kind"), {i for i, _ in _standing()}
    fighting = any(p["job"] in FIGHTING for p in _people)
    if kind in ("threat", "hurt") and standing and standing <= _faced and fighting:
        return [] if kind == "threat" else able("tend")  # the fight is on with what they knew; a wound still needs care
    if kind == "threat":
        return able("attack") or None
    if kind == "hurt":
        return able("tend") + (able("attack") if standing else []) or None
    if kind == "starving":
        return able("growing_zone") or None
    if kind == "alert" and (who := owner(_alarm.get("alert", ""))):
        return [who]
    return None


def unowned() -> str:
    """The game alert of the last alarm, when it is one: nobody may be in charge of it yet."""
    return str(_alarm.get("alert") or "") if _alarm.get("kind") == "alert" else ""


def answering(reason: str, roles: list[str]) -> None:
    _answering.update(reason=reason, roles=roles)


def answered() -> None:
    _answering.clear()


def alarm_text(role: str) -> str:
    """For an agent called while the turn goes on: what happened and that only this is asked."""
    if role not in _answering.get("roles", ()):
        return ""
    others = [r for r in _answering["roles"] if r != role]
    return (f"THE GAME WAS PAUSED IN THE MIDDLE OF THE TURN: {_answering['reason']}. Only you"
            + (f" and {', '.join(others)}" if others else "") + " were called to answer it; the orders the team gave at the "
            "start of the turn still stand. Order only what this needs now. If it is already in hand, answer no_action.")


# ---------------------------------------------------------------- who attacks

def _at(thing: dict[str, Any]) -> tuple[int, int]:
    return int(thing["position"]["x"]), int(thing["position"]["z"])


def _kind(creature: dict[str, Any]) -> dict[str, Any]:
    """Its def, name and whether it is an animal. The mod lists creatures without saying what they are."""
    if (i := int(creature["id"])) not in _kinds:
        x, z = _at(creature)
        things = engine.game("GET", "/api/v1/map/things-at", 10, {"map_id": 0, "position": {"x": x, "y": 0, "z": z}}) or []
        found = next((t for t in things if t.get("thing_id") == i), None)
        if found is None:
            return {}
        _kinds[i] = {"def": str(found["def_name"]), "name": _plain(found["label"]), "animal": "Animals" in (found.get("categories") or [])}
    return _kinds[i]


def _look(tick: int) -> None:
    if not _listening:
        _listening.append(threading.Thread(target=_listen, daemon=True))
        _listening[0].start()
    _hear()
    _told[:], _news[:] = _news[-12:], []
    _people.clear()
    _weapons.clear()
    wounds: dict[str, tuple[int, str, tuple[int, int]]] = {}  # kind of attacker: (how old, who, where)
    for raw in engine.game("GET", "/api/v1/colonists/detailed", 20) or []:
        c, work = raw.get("colonist") or raw, raw.get("colonist_work_info") or {}
        skills = {str(s.get("name")).lower(): s.get("level") for s in work.get("skills") or [] if isinstance(s, dict)}
        med = raw.get("colonist_medical_info") or {}
        hurts = med.get("hediffs") or []
        _people.append({"id": int(c["id"]), "name": str(c["name"]), "health": float(c.get("health", 1)), "at": _at(c),
                        "job": str(work.get("current_job") or ""), "skills": skills, "down": bool(med.get("is_downed")),
                        "bleed": sum(float(h.get("bleed_rate") or 0) for h in hurts),
                        "lost": max((float(h.get("severity") or 0) for h in hurts if h.get("def_name") == "BloodLoss"), default=0.0)})
        for h in (raw.get("colonist_medical_info") or {}).get("hediffs") or []:
            kind, age = str(h.get("source_def_name") or ""), int(h.get("age_ticks") or 0)
            if kind and age < FRESH and age < wounds.get(kind, (FRESH,))[0]:
                wounds[kind] = (age, str(c["name"]), _at(c))
    _tick[0] = tick
    ours = {p["id"] for p in _people}
    pawns = {int(p["id"]): p for p in engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or []}
    others = {i: p for i, p in pawns.items() if i not in ours}
    for p in _people:  # a newer mod says who is drafted; else waiting for combat is the sign
        seen = pawns.get(p["id"], {})
        p["drafted"] = bool(seen["is_drafted"]) if "is_drafted" in seen else p["job"] == "Wait_Combat"
        p["food"] = seen.get("hunger")
        if p["drafted"]:
            _drafted.setdefault(p["id"], tick)
        else:
            _drafted.pop(p["id"], None)
    for i, p in others.items():  # a newer mod says who is hostile: a raid already under way when the game was loaded too
        if p.get("is_hostile") and not p.get("is_downed") and i not in _attackers and (k := _kind(p)):
            _attackers[i] = {**k, "did": "", "seen": tick}
    if not (wounds or _targets or _attackers):
        return

    def around(place: tuple[int, int], most: float) -> list[int]:
        away = {i: math.dist(_at(p), place) for i, p in others.items()}
        return sorted((i for i, d in away.items() if d <= most), key=away.__getitem__)

    for kind, place in _targets:
        if any(math.dist(p["at"], place) < 2 for p in _people) and kind == "Human":
            continue  # it is about one of ours
        group = [(i, k) for i in around(place, 2 * NEAR)[:30] if (k := _kind(others[i]))]
        leader = next((k for _, k in group if k["def"] == kind), None)
        for i, k in group:
            if leader and (k["def"] == kind if leader["animal"] else not k["animal"]):
                _attackers.setdefault(i, {**k, "did": "", "seen": tick})
    _targets.clear()
    for kind, (age, who, place) in wounds.items():
        if kind == "Human" or kind.startswith(("Gun_", "Bow_", "MeleeWeapon_")):
            continue  # a person did it: the letter of the raid tells who
        known = [i for i, a in _attackers.items() if a["def"] == kind and i in others]
        found = known or [i for i in around(place, 40)[:25] if _kind(others[i]).get("def") == kind][:1]
        for i in found:
            _attackers.setdefault(i, {**_kinds[i], "seen": tick}).update(
                did=f"wounded {who} {age / 2500:.0f} h ago" if age > 1250 else f"wounded {who} just now", seen=max(0, tick - age))
    for i in list(_attackers):
        if i not in others or tick - _attackers[i]["seen"] > FORGET:
            del _attackers[i]
        else:
            a, at, health = _attackers[i], _at(others[i]), float(others[i].get("health", 1))
            if at != a.get("at") or health > DOWN:
                a["moved"] = tick
            down = others[i]["is_downed"] if "is_downed" in others[i] else tick - a["moved"] > STILL  # the mod knows, if newer
            a.update(at=at, health=health, down=bool(down))


def _arms() -> None:
    """What each one holds, and the weapons and armor that lie around."""
    for p in _people:
        held = (engine.game("GET", f"/api/v1/pawns/inventory?id={p['id']}", 10) or {}).get("equipment") or []
        p["weapon"] = _weapon(held[0]) if held else None
    places = [a["at"] for _, a in _standing()] or [p["at"] for p in _people]
    lying = [_weapon(t) for t in _lying()]
    _weapons.extend(sorted(lying, key=lambda w: min(math.dist(w["at"], at) for at in places))[:10] if places else [])


def _lying() -> list[dict[str, Any]]:
    return [t for t in engine.game("GET", "/api/v1/map/things?map_id=0", 20) or [] if not t.get("is_forbidden") and (
        _wearable(t) or any(str(c).startswith("Weapons") for c in t.get("categories") or []))]


def _wearable(t: dict[str, Any]) -> bool:
    return str(t.get("def_name")).startswith("Apparel_")


def _weapon(t: dict[str, Any]) -> dict[str, Any]:
    return {"id": t["thing_id"], "name": _plain(t["label"]), "at": _at(t), "gun": "WeaponsRanged" in (t.get("categories") or []),
            "wear": _wearable(t), "def": str(t.get("def_name") or "")}


def _strength(name: str) -> float:
    """About how much damage a weapon does per second, as the game data says: 0 if it does not say."""
    if name not in _power:
        found = re.search(r"about ([\d.]+) damage per second", " ".join(knowledge.facts([name])) if name else "")
        _power[name] = float(found[1]) if found else 0.0
    return _power[name]


def _what(w: dict[str, Any]) -> str:
    """armor, ranged or melee, and how hard it hits."""
    power = 0 if w["wear"] else _strength(w["def"])
    return ("armor" if w["wear"] else "ranged" if w["gun"] else "melee") + (f", about {power:g} damage per second" if power else "")


async def survey(state: Any) -> Any:
    """Find who attacks. Returns the state with them as its threats: RLE reads every incident as a threat of 0 enemies."""
    from rle.rimapi.schemas import ThreatData

    try:
        await asyncio.to_thread(_look, state.colony.tick)
        await asyncio.to_thread(_arms)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        logger.warning("could not look for danger", exc_info=True)
    groups: dict[str, list[int]] = {}
    for i, a in _standing():
        groups.setdefault(a["def"], []).append(i)
    return state.model_copy(update={"threats": [ThreatData(
        threat_id=str(ids[0]), threat_type=f"{kind} attacking", faction=None, enemy_count=len(ids),
        threat_level=min(1.0, 0.6 + 0.1 * len(ids))) for kind, ids in groups.items()]})


def _standing() -> list[tuple[int, dict[str, Any]]]:
    return [(i, a) for i, a in _attackers.items() if not a["down"]]


def happened() -> str:
    """What the game announced since the last turn, for a prompt."""
    return "WHAT HAPPENED since the last turn:\n" + "\n".join(f"- {x}" for x in _told) if _told else ""


def fallen() -> str:
    """Our people down on the ground: how long they last, the enemies near them and who could go. Advice: hold first."""
    down, enemies = [p for p in _people if p.get("down")], _standing()
    if not down:
        return ""
    lines = []
    for p in down:
        close = sum(1 for _, a in enemies if math.dist(a["at"], p["at"]) <= NEAR)
        bleeding = (f"bleeding: dies in about {max(0.0, 1 - p['lost']) / p['bleed'] * 24:.0f} hours if nobody tends them"
                    if p.get("bleed") else "not bleeding")
        able = sorted((q for q in _people if not q.get("down")), key=lambda q: math.dist(q["at"], p["at"]))[:2]
        lines.append(f"- {p['name']} (id {p['id']}) at x={p['at'][0]},z={p['at'][1]}, {bleeding}; "
                     + (f"{close} enemies within {NEAR} cells of them" if close else "no enemy near them") + "; closest who could go: "
                     + (", ".join(f"{q['name']} {math.dist(q['at'], p['at']):.0f} cells" for q in able) or "nobody"))
    return ("OUR FALLEN, down and unable to move:\n" + "\n".join(lines) + "\nRaiders carry off whoever lies down and leave the "
            "map with them: that colonist is lost to the colony. Rescue now if no enemy is near them, or if they would bleed out "
            "or be carried off before the fight ends. While enemies are close, hold them off first: whoever carries someone "
            "does not fight, and both may be lost. rescue sends one colonist to carry them to a bed, which the game chooses; "
            "without it the game does it only through somebody up, not drafted, with Doctor work on.")


def drafted(fighting: bool) -> str:
    """Who is drafted now, for how long and how hungry: a drafted colonist neither eats nor sleeps, and starves."""
    held = [p for p in _people if p.get("drafted") and not p.get("down")]
    if not held:
        return ""
    lines = []
    for p in held:
        since = _drafted.get(p["id"])
        hours = f"drafted for {max(0, (_tick[0] - since) // HOUR)} hours" if since is not None else "drafted"
        food = f", food {float(p['food']):.0%} full" if p.get("food") is not None else ""
        lines.append(f"- {p['name']} (id {p['id']}), {hours}{food}")
    head = "DRAFTED NOW" if fighting else "NO ENEMY LEFT STANDING, AND STILL DRAFTED"
    return (f"{head} (the game: a drafted colonist does not work, eat nor sleep, and in the end starves or breaks; "
            "draft with is_drafted false lets them go back to their life):\n" + "\n".join(lines))


def text() -> str:
    """The danger and who can face it, for a prompt."""
    enemies = _standing()
    held = drafted(bool(enemies))
    if not enemies:
        return "\n\n".join(x for x in (held, fallen()) if x)

    def near(at: tuple[int, int]) -> float:
        return min(math.dist(at, a["at"]) for _, a in enemies)

    _faced.update(i for i, _ in enemies)
    fit = [p for p in _people if not p.get("down") and p.get("weapon") and p["health"] >= 0.5]
    said = [f"- {a['name']} (target {i}) at x={a['at'][0]},z={a['at'][1]}, health {a['health']:.0%}"
            + (f", {a['did']}" if a["did"] else "") for i, a in enemies[:12]]
    if len(enemies) > 12:
        said.append(f"- and {len(enemies) - 12} more")
    hands = [f"- {p['name']} (id {p['id']}), {near(p['at']):.0f} cells away: health {p['health']:.0%}, Melee "
             f"{p['skills'].get('melee', '?')}, Shooting {p['skills'].get('shooting', '?')}, "
             + (p["weapon"]["name"] if p.get("weapon") else "unarmed") + (f", doing {p['job']}" if p["job"] else "")
             + f". {_verdict(p)}" + _only(p) for p in sorted(_people, key=lambda p: near(p["at"]))]
    odds = (f"FORCES: {len(enemies)} of them standing against {len(fit)} of us up, armed and above half health"
            + (f" ({', '.join(p['name'] for p in fit)})" if fit else "") + ". "
            + ("Fewer of us: going out to them risks losing the ones who go; behind walls at the base they come to us."
               if len(fit) < len(enemies) else "We are at least as many."))
    return ("DANGER NOW. These attack the colony and do not stop by themselves; everything else can wait:\n" + "\n".join(said)
            + f"\n{odds}"
            + "\nOUR PEOPLE, the closest first:\n" + "\n".join(hands)
            + _rack()
            + "\nattack is the order that fights: one for each fighter, with the target and, if unarmed, a weapon on the way. "
              "Someone only drafted and unarmed stands still while the others are bitten. Keep the badly hurt out of it. Against a "
              "strong group, wait for them drafted, with guns and behind walls."
            + (f"\n\n{held}" if held else "")
            + (f"\n\n{down}" if (down := fallen()) else ""))


KEY = ("Doctor", "Cooking", "Hunting", "Growing")  # work the colony cannot go without for long


def _only(p: dict[str, Any]) -> str:
    """The key work nobody else up has on: losing this one loses the work too."""
    from rimharness import chief  # chief reads this module

    up = [str(q["id"]) for q in _people if not q.get("down")]
    alone = [w for w in KEY if chief._last_work.get(str(p["id"]), {}).get(w, 0) > 0
             and not any(chief._last_work.get(i, {}).get(w, 0) > 0 for i in up if i != str(p["id"]))]
    return f" The only one up with {', '.join(alone)} on." if alone else ""


def _rack() -> str:
    return "\nWEAPONS AND ARMOR NOBODY HOLDS:\n" + "\n".join(
        f"- {w['name']} (weapon {w['id']}, {_what(w)}) at x={w['at'][0]},z={w['at'][1]}"
        for w in _weapons) if _weapons else ""


def _picks() -> list[str]:
    """The best gun lying around for each who would shoot better with it: the best shooters first."""
    guns = sorted((w for w in _weapons if w["gun"]), key=lambda w: -_strength(w["def"]))
    out = []
    for p in sorted(_people, key=lambda p: -(p["skills"].get("shooting") or 0)):
        held = p.get("weapon")
        have = _strength(held["def"]) if held and held["gun"] else 0
        if guns and _strength(guns[0]["def"]) > have:
            w = guns.pop(0)
            out.append(f"{p['name']} (Shooting {p['skills'].get('shooting', '?')}) -> {w['name']} (weapon {w['id']})"
                       + (f" instead of {held['name']}" if held else ""))
    return out


def _makeable() -> list[str]:
    """The guns the colony could make now: research done. The best first."""
    from rimharness import layout

    if not layout._researched:  # what is researched is not known yet: better nothing than guns nobody can make
        return []
    made = []
    for name, facts in knowledge.weapons():
        power = re.search(r"ranged:.*?about ([\d.]+) damage per second", facts)
        where = re.search(r"made at ([^;]+)", facts)
        if power and where and not layout.locked(name):
            cost = re.search(r"made from ([^;]+)", facts)
            made.append((float(power[1]), f"{name} (about {power[1]} damage per second; {cost[1] if cost else 'no materials'}; "
                                          f"at {where[1]})"))
    return [x for _, x in sorted(made, reverse=True)[:4]]


def _verdict(p: dict[str, Any]) -> str:
    """FIT, NOT IDEAL or NOT FIT to fight, and why: what a player would look at before sending them."""
    weapon, health, shooting = p.get("weapon"), float(p.get("health", 1)), p["skills"].get("shooting") or 0
    why = []
    if p.get("job") in ("Wait_Downed", "Downed") or health < 0.25:
        return "NOT FIT: down or nearly. Keep them out; rescue them when it is safe"
    if not weapon:
        why.append("unarmed: hand to hand is the worst way to fight" + ("; equip a gun first" if any(w["gun"] for w in _weapons) else ""))
    elif not weapon["gun"]:
        why.append("only a melee weapon" + ("; a gun lies around, better take it" if any(w["gun"] for w in _weapons) else ""))
    if health < 0.6:
        why.append(f"hurt, {health:.0%} health: a few hits down them")
    if weapon and weapon["gun"] and shooting < 4:
        why.append(f"a poor shot (Shooting {shooting})")
    return (("NOT FIT" if not weapon or health < 0.4 else "NOT IDEAL") + ": " + "; ".join(why)) if why else "FIT"


def fit(p: dict[str, Any]) -> str:
    """One colonist, what they fight with, and the verdict."""
    held = f"{p['weapon']['name']} ({_what(p['weapon'])})" if p.get("weapon") else "unarmed"
    return (f"{p['name']} (id {p['id']}, Shooting {p['skills'].get('shooting') or 0}, Melee {p['skills'].get('melee') or 0}, "
            f"{float(p.get('health', 1)):.0%} health, {held}): {_verdict(p)}")


def fitness(name: str = "") -> str:
    """fit for one colonist by name, or for all, best fighters first. A hint: the agent decides."""
    people = [p for p in _people if not name or p["name"].lower() == name.lower().strip()] or (
        [] if name else _people)
    if not people:
        return f"Nobody called {name!r}. Colonists: {', '.join(p['name'] for p in _people) or 'none looked at this turn'}."
    order = sorted(people, key=lambda p: (not (p.get("weapon") or {}).get("gun"), -float(p.get("health", 1))))
    return "\n".join(fit(p) for p in order)


def armory() -> str:
    """Who is armed and with what, how many guns are missing and where to get them, while nothing happens."""
    if _standing() or not _people:
        return ""
    guns = sum(1 for p in _people if p.get("weapon") and p["weapon"]["gun"])
    lines = [f"WEAPONS, a reserve like food: {guns} of {len(_people)} colonists hold a ranged weapon" + (
        f" -> {len(_people) - guns} TO GET. Without one they fight hand to hand, the worst way to fight: arm them before "
        "the next raid, as you keep meals before hunger." if guns < len(_people) else ".")]
    lines.append("WHO IS ARMED: " + "; ".join(
        f"{p['name']} (id {p['id']}, Melee {p['skills'].get('melee', '?')}, Shooting {p['skills'].get('shooting', '?')}): "
        + (f"{p['weapon']['name']} ({_what(p['weapon'])})" if p.get("weapon") else "unarmed") for p in _people) + "." + _rack())
    if picks := _picks():
        lines.append("BEST CHOICE (a hint; a gun beats any melee weapon): " + "; ".join(picks) + ".")
    if guns < len(_people) and (made := _makeable()):
        lines.append("GUNS THE COLONY CAN MAKE NOW (order them with craft): " + "; ".join(made) + ".")
    lines.append("Order equip to have somebody take a weapon.")
    return "\n".join(lines)


# ---------------------------------------------------------------- fighting

def equip(params: dict[str, Any]) -> None:
    """Have a colonist take a weapon or put armor on: by its number or by its name, the closest of those."""
    who, wanted = int(params["colonist_id"]), str(params.get("weapon") or params.get("thing_id") or params.get("def_name") or "").strip()
    there = next((_at(p) for p in engine.game("GET", "/api/v1/colonists", 10) or [] if int(p["id"]) == who), (0, 0))
    lying = sorted(_lying(), key=lambda t: math.dist(_at(t), there))
    found = next((t for t in lying if wanted and (wanted == str(t["thing_id"]) or wanted.lower() in (
        str(t["def_name"]).lower(), _plain(t["label"]).split(" (")[0].lower()))), None)
    if found is None:
        raise ValueError(f"nobody can take {wanted or 'that'}: it does not lie anywhere. There are: "
                         + (", ".join(f"{t['def_name']} {t['thing_id']}" for t in lying[:10]) or "no weapons"))
    _job(who, "Wear" if _wearable(found) else "Equip", int(found["thing_id"]))


RESCUE = "/api/v1/pawn/rescue"  # a newer RIMAPI


def rescue(params: dict[str, Any]) -> None:
    """Carry one of ours who is down to a bed, as the player's rescue order does: the game checks it and chooses the bed."""
    who, target = params.get("colonist_id"), params.get("target") or params.get("target_id")
    if not str(who or "").isdigit() or not str(target or "").isdigit():
        raise ValueError('rescue needs target_colonist_id (who carries) and "target": the id of one of OUR FALLEN')
    if not engine.offers(RESCUE):
        raise ValueError("this version of RIMAPI cannot order a rescue: the game carries the fallen to a bed only through "
                         "somebody up, not drafted, with Doctor work on; the chief sets work")
    try:
        engine.game("POST", RESCUE, 10, {"pawn_id": int(who), "target_pawn_id": int(target)})
    except httpx.HTTPStatusError as e:
        raise ValueError(engine.reason(e)) from e


def attack(params: dict[str, Any]) -> None:
    """Send a colonist against one enemy: hand to hand, or drafted and within range if they hold a gun."""
    who, target = int(params["colonist_id"]), params.get("target") or params.get("target_thing_id") or params.get("target_id")
    others = {int(p["id"]): p for p in engine.game("GET", "/api/v1/map/pawns?map_id=0", 20) or []}
    if not str(target or "").strip().isdigit() or int(target) not in others:
        raise ValueError(f"attack needs a target that is on the map; {target!r} is not. Enemies now: "
                         + (", ".join(f"{a['name']} {i}" for i, a in _standing()) or "none known"))
    target = int(target)
    if weapon := params.get("weapon"):
        equip({"colonist_id": who, "weapon": weapon})
    held = (engine.game("GET", f"/api/v1/pawns/inventory?id={who}", 10) or {}).get("equipment") or []
    if held and not weapon and _weapon(held[0])["gun"]:
        engine.game("POST", "/api/v1/pawn/edit/status", 10, {"pawn_id": who, "is_drafted": True})
        me, it = _at(others[who]), _at(others[target])
        spot = _shooting_spot(me, it)  # out of range or behind walls, the order alone leaves them standing there waiting
        far = spot is not None
        if spot:
            _job(who, "Goto", at=spot)
        # as the player's order to shoot: left drafted to fire by themselves, one shot no enemy in a game for hours
        _job(who, "AttackStatic", target, queue=far)
        return
    _job(who, "AttackMelee", target, queue=bool(weapon))


def _shooting_spot(me: tuple[int, int], it: tuple[int, int]) -> tuple[int, int] | None:
    """Where to walk to shoot at a target: past the last wall, door or rock the base knows of on the line between, or
    within 10 cells if it is out of range. None if it can be shot from where they stand."""
    from rimharness import layout

    far = math.dist(me, it)
    steps = int(far * 2) + 1
    line = list(dict.fromkeys((round(me[0] + (it[0] - me[0]) * k / steps), round(me[1] + (it[1] - me[1]) * k / steps))
                              for k in range(1, steps)))
    walls = [i for i, c in enumerate(line) if c != it and (layout._barrier(layout._built.get(c, "")) or c in layout._rock)]
    if walls:
        return line[min(walls[-1] + 2, len(line) - 1)]
    if far > 20:  # out of the range of almost any gun
        return round(it[0] + (me[0] - it[0]) * 10 / far), round(it[1] + (me[1] - it[1]) * 10 / far)
    return None


def _job(who: int, job: str, thing: int | None = None, at: tuple[int, int] | None = None, queue: bool = False) -> None:
    body: dict[str, Any] = {"pawn_id": who, "job_def": job, "queue": queue}
    if thing is not None:
        body["target_thing_id"] = thing
    if at:
        body["target_position"] = {"x": at[0], "y": 0, "z": at[1]}
    engine.game("POST", "/api/v1/pawn/job", 10, body)
