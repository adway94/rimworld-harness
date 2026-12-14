"""Everything RLE calls. The patch in patches/ imports only this module."""

import asyncio
from typing import Any

from rimharness import control, goals, layout, sites, stock, supply
from rimharness.agents import refresh
from rimharness.chief import review
from rimharness.control import turn, wait
from rimharness.goals import remember
from rimharness.layout import building, marked, room
from rimharness.prompts import extend, receive
from rimharness.sites import place
from rimharness.stock import available, craft

__all__ = ["available", "building", "craft", "demolish", "extend", "floor", "marked", "place", "receive", "refresh", "remember", "review", "room", "survey", "turn", "wait"]


async def survey(state: Any) -> Any:
    """Look at the base, the map and the stock before the agents think. Returns the state with what was found."""
    state = await sites.crops(await layout.survey(state))
    await sites.survey(state, layout.reserved(), layout.free_lots())
    state = await stock.survey(state)
    await supply.survey(state)
    control.report("colony", tick=state.colony.tick, date=await asyncio.to_thread(goals.date), food=state.resources.food,
                   wood=state.resources.wood, people={c.colonist_id: c.name for c in state.colonists})
    return state


async def demolish(params: dict[str, Any]) -> None:
    await asyncio.to_thread(layout.demolish, params)


async def floor(params: dict[str, Any]) -> None:
    await asyncio.to_thread(layout.floor, params)
