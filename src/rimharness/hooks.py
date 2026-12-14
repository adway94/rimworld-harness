"""Everything RLE calls. The patch in patches/ imports only this module."""

import asyncio
from typing import Any

from rimharness import layout, sites, stock
from rimharness.agents import refresh
from rimharness.chief import review
from rimharness.control import turn, wait
from rimharness.goals import remember
from rimharness.layout import building, room
from rimharness.prompts import extend, receive
from rimharness.sites import place
from rimharness.stock import available, craft

__all__ = ["available", "building", "craft", "demolish", "extend", "floor", "place", "receive", "refresh", "remember", "review", "room", "survey", "turn", "wait"]


async def survey(state: Any) -> Any:
    """Look at the base, the map and the stock before the agents think. Returns the state with what was found."""
    state = await sites.crops(await layout.survey(state))
    await sites.survey(state, layout.reserved(), layout.free_lots())
    return await stock.survey(state)


async def demolish(params: dict[str, Any]) -> None:
    await asyncio.to_thread(layout.demolish, params)


async def floor(params: dict[str, Any]) -> None:
    await asyncio.to_thread(layout.floor, params)
