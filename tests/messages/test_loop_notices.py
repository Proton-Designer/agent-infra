"""The loop breaker asks Ayman nothing (PAIR-LIMIT-PROGRESS D, 2026-12-29): a stopped chain takes a break and reopens by itself.
The daily digest has one line, only about chains that got as far as the 4 h step. (Before, each stop sent him a line.)"""

from __future__ import annotations

import pytest

from hub.db.util import now
from hub.limits import manager
from hub.messages import breaks
from tests.hubtest import as_, hub
from tests.limits.test_limits import _send

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=["hop", "pair"])
def breaker(request, monkeypatch):
    if request.param == "pair":
        monkeypatch.setattr(manager, "PAIR_LIMIT", 3)


async def test_a_stop_sends_him_nothing_and_a_short_one_is_not_in_the_digest(tmp_path, breaker):
    async with hub(tmp_path) as (c, db):
        body = {"name": "one", "members": ["bob", "ayman"]}
        room = (await c.post("/v1/rooms", json=body, headers=as_("alice"))).json()["id"]
        top = (await _send(c, room, "ayman", "start")).json()["id"]
        codes = []
        for i in range(12):
            sent = await _send(c, room, ("alice", "bob")[i % 2], f"m{i}", thread_root=top)
            codes.append(sent.status_code)
        assert 409 in codes
        assert not await db.fetchall("SELECT 1 FROM messages WHERE room_id='dm:ayman:system'")
        assert await breaks.digest_line(db, "2026-01-01T00:00:00.000Z") == ""


async def test_the_digest_names_a_chain_that_reached_the_4_h_step(tmp_path):
    async with hub(tmp_path) as (_, db):
        async with db.write() as w:
            for step in (1, 2, 3, 4):
                await w.execute(
                    "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,'alice','limit.break','r',?)",
                    (f"b{step}", now(), f'{{"agents": "alice,bob", "step": {step}}}'),
                )
        line = await breaks.digest_line(db, "2026-01-01T00:00:00.000Z")
        assert line == "Long loop breaks: alice + bob: 4 breaks, no progress."
