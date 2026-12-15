"""The letters on the right side of the screen: the ones done with go, as a player who read them would.

A quest's letter is done with when the quest ends; a raid's, when nobody is left fighting; a letter that only tells
something, after a day. Letters that wait for a choice stay, and every letter stays in the game's history. A mod with
the letters endpoints does it each turn; an older one cannot, and `games.tidy_letters` does it in the passing copy that
`prison.py` makes now and then.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from rimharness import engine, memory, watch

logger = logging.getLogger("rimharness")
DAY = 60_000  # ticks
CALM = 15_000  # ticks: six hours after a threat with nobody standing, it is over
THREATS = ("ThreatBig", "ThreatSmall")
TELL = THREATS + ("NegativeEvent", "NeutralEvent", "PositiveEvent", "Death", "NewQuest", "RitualOutcomePositive",
                  "RitualOutcomeNegative")  # kinds that only tell: a choice has its own kinds
_live: list[bool | None] = memory.keep([None], "letters._live")  # whether the mod lists letters; None until asked


def live() -> bool:
    """Whether the mod can dismiss letters, so no passing copy is needed for them."""
    return bool(_live[0])


def done(letter: dict[str, Any], tick: int, calm: bool) -> bool:
    """Whether a player who read this letter would have dismissed it by now."""
    if not letter.get("can_dismiss"):
        return False
    age, kind, state = tick - int(letter.get("arrival_tick") or 0), str(letter.get("def_name") or ""), letter.get("quest_state")
    if state:
        return str(state).startswith("Ended") or (state != "Ongoing" and kind in TELL and age > DAY)
    return kind in TELL and (age > DAY or (kind in THREATS and calm and age > CALM))


def tidy(tick: int) -> int:
    """Dismiss the letters done with. Returns how many went."""
    if _live[0] is False:
        return 0
    try:
        letters = engine.game("GET", "/api/v1/letters", 10) or []
        _live[0] = True
        gone = [int(x["id"]) for x in letters if done(x, tick, not watch._standing())]
        if gone:
            engine.game("POST", "/api/v1/letters/dismiss", 10, {"letter_ids": gone})
            logger.info("letters dismissed: %s", gone)
        return len(gone)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404 and _live[0] is None:
            _live[0] = False  # an older mod: the passing copy does it
        return 0
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return 0
