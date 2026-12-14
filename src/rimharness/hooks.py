"""Everything RLE calls. The patch in patches/ imports only this module."""

from typing import Any

from rimharness import sites, stock
from rimharness.agents import refresh
from rimharness.control import turn, wait
from rimharness.goals import remember, review
from rimharness.prompts import extend, receive
from rimharness.sites import place
from rimharness.stock import available, craft

__all__ = ["available", "craft", "extend", "place", "receive", "refresh", "remember", "review", "survey", "turn", "wait"]


async def survey(state: Any) -> Any:
    """Look at the map and the stock before the agents think. Returns the state with the real amounts."""
    await sites.survey(state)
    return await stock.survey(state)
