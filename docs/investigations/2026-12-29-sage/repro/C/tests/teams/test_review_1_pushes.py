# ruff: noqa
"""Reviewer 1: C's "one dead agent, three senders = three pushes", with the real ladder and the unread alarm on (production) or off."""
from datetime import UTC, datetime, timedelta
import pytest
from hub.delivery import ladder, unread
from hub.messages import attention, system_posts
from tests.delivery.conftest import add_message, hub  # noqa
from tests.teams.test_repro_C_10_owner_pushes import att, drain  # noqa

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("alarm", ["on", "off"])
async def test_one_dead_agent_three_senders(att, alarm):
    now = datetime.now(UTC)
    for a in ("deaf", "s1", "s2", "s3"):
        await att.make(a, scopes=["hub:read", "hub:send"])
    await ladder.sweep(att.db, now)
    for s in ("s1", "s2", "s3"):
        async with att.db.write() as c:
            room = await system_posts._ensure_dm(c, s, "deaf")
        await add_message(att, s, room=room, body="x")
    for m in range(0, 40):  # 40 minutes, minute by minute, each loop as it runs live
        at = now + timedelta(minutes=m)
        await ladder.sweep(att.db, at)
        await unread.sweep(att.db, None, unread.Config(alarm=alarm), at)
        await attention.collect(att.db, None, at)
        got = await drain(att, at)
    print("RESULT", alarm, got)
    assert len(got) == 1, got
