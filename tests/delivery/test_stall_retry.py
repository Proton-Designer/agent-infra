"""DB-READ-CONN: a wake tick or ladder sweep cut short by a stalled read runs again at once, and only once."""
# ruff: noqa: F811  (pytest fixtures imported from the sibling wake test modules)

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from hub.db.conn import ReadStalled
from hub.delivery import ladder
from hub.delivery.wake import WakeDispatcher, _Pending
from tests.delivery.conftest import add_message
from tests.delivery.test_wake import rig  # noqa: F401
from tests.delivery.test_wake_github import _duet, gh  # noqa: F401


def stalls(times: int) -> tuple[list[int], object]:
    calls: list[int] = []

    async def run(*_: object) -> list:
        calls.append(1)
        if len(calls) <= times:
            raise ReadStalled("stalled")
        return []

    return calls, run


@pytest.mark.parametrize(("times", "expected"), [(0, 1), (1, 2), (5, 2)])
async def test_a_tick_is_retried_once(times, expected, caplog):
    calls, tick = stalls(times)
    with caplog.at_level(logging.ERROR):
        await WakeDispatcher._tick_retrying(SimpleNamespace(tick=tick))  # type: ignore[arg-type]
    assert len(calls) == expected


@pytest.mark.parametrize(("times", "expected"), [(0, 1), (1, 2), (5, 2)])
async def test_a_sweep_is_retried_once_before_the_next_period(times, expected, monkeypatch):
    calls, sweep = stalls(times)
    monkeypatch.setattr(ladder, "sweep", sweep)
    job = asyncio.create_task(ladder.loop(None, every_s=3600))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    job.cancel()
    assert len(calls) == expected


async def test_a_wake_that_waited_goes_with_the_retried_tick_after_a_stalled_read(gh, monkeypatch):
    """The step that handles one agent's wake catches its own errors; a stalled read is not one of those it puts off by a minute."""
    room = await _duet(gh)
    _, seq = await add_message(gh.hub, "sender", room=room)
    waiting = _Pending()
    gh.d._count(waiting, "a DM", "sender", room, seq)
    await gh.d._hold("duet", waiting, gh.d._now())
    wanted, stalled = gh.d._still_wanted, []

    async def once(*a):
        if not stalled:
            stalled.append(1)
            raise ReadStalled("stalled")
        return await wanted(*a)

    monkeypatch.setattr(gh.d, "_still_wanted", once)
    await gh.d._tick_retrying()
    assert (stalled, len(gh.calls)) == ([1], 1)
