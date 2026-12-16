"""Everything RLE calls. The patch in patches/ imports only this module."""

import asyncio
from typing import Any

from rimharness import agents, alerts, chief, control, goals, guides, layout, ledger, letters, places, prison, quests, requests, sites, stock, supply, taming, tools, watch
from rimharness.agents import refresh
from rimharness.chief import quiet, review
from rimharness.control import turn
from rimharness.goals import remember
from rimharness.layout import building, marked, room
from rimharness.prompts import extend, receive
from rimharness.sites import place
from rimharness.stock import craft

__all__ = ["alarm", "answered", "attack", "building", "capture", "complete", "craft", "demolish", "equip", "extend", "floor", "furnish", "give", "map_changed", "marked", "place", "prisoner", "quiet", "receive", "refresh", "remember", "rescue", "cancel_plan", "remove_zone", "move_building", "review", "room", "survey", "tame", "turn", "unforbid", "wait"]

QUIET = 2  # times longer that the game runs in a quiet turn


async def survey(state: Any) -> Any:
    """Look at the base, the map and the stock before the agents think. Returns the state with what was found."""
    state = await sites.crops(await layout.survey(state))
    await sites.survey(state, layout.reserved(), layout.free_lots())
    await asyncio.to_thread(places.look)
    tools.survey(state)
    state = await stock.survey(await watch.survey(state))
    await supply.survey(state)
    alerts.survey(state)
    await taming.survey(state.colony.tick)
    await prison.survey()
    await asyncio.to_thread(letters.tidy, state.colony.tick)
    await asyncio.to_thread(guides.look_up, state.colony.tick)
    date = await asyncio.to_thread(goals.date)
    control.report("colony", tick=state.colony.tick, date=date, food=state.resources.food,
                   wood=state.resources.wood, people={c.colonist_id: c.name for c in state.colonists})
    await asyncio.to_thread(ledger.write, state, date)
    await asyncio.to_thread(requests.turn, state.colony.tick)
    return state


async def wait(seconds: float, pause_game: Any, answer: Any = None) -> None:
    """Let the game run until the next turn. With everything in order it runs longer.

    An alarm is answered by `answer` (RLE pauses the game, asks the agents of `alarm` and plays what they order) and the
    turn goes on; without it, or when the alarm concerns everybody, the turn ends."""
    await asyncio.to_thread(watch.start)
    await control.wait(control.interval(seconds) * (QUIET if quiet() else 1), pause_game, _meanwhile, answer)


async def alarm(state: Any, reason: str) -> tuple[Any, list[str] | None]:
    """Before an alarm is answered while the turn goes on: a fresh look at danger and stock, and who answers it.

    None: nobody alone, the turn ends. An empty list: it is already in hand, the game goes on."""
    state = await stock.survey(await watch.survey(state))
    team = agents.load()
    roles = watch.answers(team, alerts.owner)
    if roles is None and (label := watch.unowned()):  # a critical alert nobody has: the chief says who, alone
        roles = await chief.designate(state, label, team)
    if roles is not None:
        watch.answering(reason, roles)
    control.report("subturn", reason=reason, roles=roles)
    return state, roles


def answered() -> None:
    watch.answered()
    control.report("answered")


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


async def rescue(params: dict[str, Any]) -> None:
    await asyncio.to_thread(watch.rescue, params)


async def attack(params: dict[str, Any]) -> None:
    await asyncio.to_thread(watch.attack, params)


async def equip(params: dict[str, Any]) -> None:
    await asyncio.to_thread(watch.equip, params)


async def give(params: dict[str, Any]) -> None:
    await asyncio.to_thread(quests.give, params)


async def move_building(params: dict[str, Any]) -> None:
    await asyncio.to_thread(places.move_building, params)


async def remove_zone(params: dict[str, Any]) -> None:
    await asyncio.to_thread(sites.remove_zone, params)


async def cancel_plan(params: dict[str, Any]) -> None:
    await asyncio.to_thread(supply.cancel, params)


async def unforbid(params: dict[str, Any]) -> None:
    await asyncio.to_thread(stock.unforbid, params)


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
