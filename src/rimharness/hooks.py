"""Everything RLE calls. The patch in patches/ imports only this module."""

import asyncio
from typing import Any

from rimharness import alerts, control, goals, guides, layout, places, prison, sites, stock, supply, taming, tools, watch
from rimharness.agents import refresh
from rimharness.chief import quiet, review
from rimharness.control import turn
from rimharness.goals import remember
from rimharness.layout import building, marked, room
from rimharness.prompts import extend, receive
from rimharness.sites import place
from rimharness.stock import available, craft

__all__ = ["attack", "available", "building", "capture", "complete", "craft", "demolish", "equip", "extend", "floor", "furnish", "map_changed", "marked", "place", "prisoner", "quiet", "receive", "refresh", "remember", "review", "room", "survey", "tame", "turn", "wait"]

QUIET = 2  # times longer that the game runs in a quiet turn


async def survey(state: Any) -> Any:
    """Look at the base, the map and the stock before the agents think. Returns the state with what was found."""
    state = await sites.crops(await layout.survey(state))
    await sites.survey(state, layout.reserved(), layout.free_lots())
    tools.survey(state)
    state = await stock.survey(await watch.survey(state))
    await supply.survey(state)
    alerts.survey(state)
    await taming.survey(state.colony.tick)
    await prison.survey()
    await asyncio.to_thread(guides.look_up, state.colony.tick)
    control.report("colony", tick=state.colony.tick, date=await asyncio.to_thread(goals.date), food=state.resources.food,
                   wood=state.resources.wood, people={c.colonist_id: c.name for c in state.colonists})
    return state


async def wait(seconds: float, pause_game: Any) -> None:
    """Let the game run until the next turn, or until something goes wrong. With everything in order it runs longer."""
    await asyncio.to_thread(watch.start)
    await control.wait(control.interval(seconds) * (QUIET if quiet() else 1), pause_game, _meanwhile)


_map: str | None = None  # what the map agent read last time


def map_changed(state: Any) -> bool:
    """Whether the map agent has something new to read: buildings, zones, rooms, ore, season or people.

    Who walks where and the temperature of a room change every turn and are left out."""
    global _map
    m = state.map
    now = repr((m.season, state.colony.population, sorted((s.def_name, repr(s.position)) for s in m.structures),
                [z.model_dump() for z in m.zones], [o.model_dump() for o in m.ore_deposits],
                sorted(repr({k: v for k, v in r.model_dump().items() if k != "temperature"}) for r in m.rooms)))
    changed, _map = now != _map, now
    if not changed:
        control.report("same_map")
    return changed


def _meanwhile() -> str:
    taming.step()
    prison.step()
    return watch.trouble()


async def complete(role: str, provider: Any, messages: Any, **kw: Any) -> Any:
    """The model's answer to an agent, after the questions it asked its tools."""
    return await tools.complete(role, provider, messages, **kw)


async def demolish(params: dict[str, Any]) -> None:
    await asyncio.to_thread(layout.demolish, params)


async def attack(params: dict[str, Any]) -> None:
    await asyncio.to_thread(watch.attack, params)


async def equip(params: dict[str, Any]) -> None:
    await asyncio.to_thread(watch.equip, params)


async def tame(params: dict[str, Any]) -> None:
    await asyncio.to_thread(taming.tame, params)


async def capture(params: dict[str, Any]) -> None:
    await asyncio.to_thread(prison.capture, params)


async def prisoner(params: dict[str, Any]) -> None:
    await asyncio.to_thread(prison.prisoner, params)


async def furnish(params: dict[str, Any]) -> None:
    await asyncio.to_thread(places.furnish, params)


async def floor(params: dict[str, Any]) -> None:
    await asyncio.to_thread(layout.floor, params)
