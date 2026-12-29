"""DB-READ-CONN: a wake tick or ladder sweep cut short by a stalled read runs again at once, and only once."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from hub.db.conn import ReadStalled
from hub.delivery import ladder
from hub.delivery.wake import WakeDispatcher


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
