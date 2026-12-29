"""The Board's own quiet push: it speaks of the Mini and nothing else, and steps back when the whole hub has an off-site alarm."""

from __future__ import annotations

import pytest

from hub.items.sender import QUIET_ID, QUIET_TEXT, Config, Sender
from tests.items.conftest import MIN, TZ, World, local


async def test_a_dead_mini_rings_once_25_to_45_min_later(world: World):
    await world.run(local(11))
    world.mini = False
    await world.run(local(20))
    [at] = world.quiet()
    assert 25 * MIN <= at - local(11) <= 45 * MIN


@pytest.mark.parametrize("source", ["mail", "calendar", "both"])
async def test_a_lost_google_sign_in_never_says_that_the_mini_is_gone(world: World, source):
    await world.run(local(11))
    world.mail_ok = source == "calendar"
    world.calendar_ok = source == "mail"
    await world.run(local(16))
    assert world.quiet() == []
    lost = {"both": {"mail", "calendar"}}.get(source, {source})
    assert {text.split()[3] for _, text in world.told()} == lost
    assert all(text.startswith("No news from") for _, text in world.told())
    world.mini = False  # and it still tells of a real one
    await world.run(local(18))
    assert len(world.quiet()) == 1


async def test_with_the_off_site_alarm_on_it_takes_its_own_back_and_sends_no_more(world: World):
    await world.run(local(11))
    assert QUIET_ID in world.push.held
    world.sender = Sender(
        world.db, world.push, Config(mode="on", tz=TZ, titles=True, quiet_push=False)
    )
    await world.run(local(11, 5))
    assert QUIET_ID not in world.push.held
    world.mini = False
    await world.run(local(20))
    assert world.quiet() == [] and QUIET_TEXT not in [b for _, b in await world.lines()]
