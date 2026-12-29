"""Item 21: what the board's quiet push covers. PASS = as described in the findings."""

from __future__ import annotations

import pytest

from hub.db import migrate
from hub.items.sender import QUIET_ID, QUIET_TEXT
from tests.items.conftest import FakePush, World, local


async def _world(db, *watch: str, mode: str = "on") -> World:
    now = local(10)
    w = World(db, FakePush(now), now, mode=mode)
    if watch:
        await w.watch(*watch)
    return w


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
async def test_without_a_collector_a_dead_mini_says_nothing(db, mode):
    w = await _world(db, mode=mode)
    await w.run(local(11))
    w.mini = False
    await w.run(local(20))
    assert w.push.phone == []


async def test_with_a_collector_a_dead_mini_rings_25_to_45_min_later(db):
    w = await _world(db, "calendar", "mail")
    await w.run(local(11))
    w.mini = False
    await w.run(local(20))
    [(at, what, text)] = w.push.phone
    assert what == QUIET_ID and text == QUIET_TEXT
    assert 25 <= (at - local(11)).total_seconds() / 60 <= 45


async def test_a_google_sign_in_that_ends_says_the_mini_is_gone_while_it_is_fine(db):
    w = await _world(db, "calendar", "mail")
    await w.run(local(11))
    w.mail_ok = False  # the hub, the Mini and the calendar are all well
    await w.run(local(13))
    assert QUIET_TEXT in [t for _, _, t in w.push.phone]


async def test_ntfy_down_when_the_mini_dies_and_no_push_was_held(db):
    w = await _world(db, "calendar", "mail")
    w.push.down = True  # since the start: nothing was ever handed over
    await w.run(local(11))
    w.mini, w.push.down = False, False
    await w.run(local(20))
    assert w.push.phone == []
