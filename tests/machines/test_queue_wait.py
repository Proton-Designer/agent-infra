# ruff: noqa: F811
"""JOBS-LEASE: a long queue wait reaches the waiting agent's team lead at 30 min and Ayman only at 2 h, each once."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from hub.machines import service
from hub.messages import attention
from tests.machines.test_always_on import on, pushes  # noqa: F401
from tests.machines.test_machines import METRICS, make, put

pytestmark = pytest.mark.asyncio


def waiting(seconds: int, who: str = "eng9") -> dict:
    return {
        **METRICS,
        "queue": {
            "who": who,
            "lane": "test",
            "waited_s": seconds,
            "why": "holding: memory pressure is critical",
        },
    }


async def told(hub, agent: str) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT m.body FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=?"
        " WHERE m.sender_id='system' AND m.body LIKE '%has waited%' ORDER BY m.seq",
        (agent,),
    )
    return [r["body"] for r in rows]


async def test_the_lead_hears_at_thirty_minutes_and_ayman_at_two_hours_once(hub):
    h = hub.h(hub.admin)
    await make(hub, "lead9", ["hub:read", "hub:send"])
    await make(hub, "eng9", ["hub:read", "hub:send"])
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy)"
            " VALUES ('r9','team9','group','system','2026-01-01','all','admins')"
        )
        await c.execute(
            "INSERT INTO teams(id, name, host, lead_agent_id, room_id, created_at, updated_at)"
            " VALUES ('t9','T9','mini','lead9','r9','2026-01-01','2026-01-01')"
        )
        for a in ("lead9", "eng9"):
            await c.execute(
                "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at)"
                " VALUES ('t9', ?, 'Engineer', 'sonnet', '2026-01-01')",
                (a,),
            )

    async def report(seconds: int) -> None:
        r = await put(hub, h, metrics=waiting(seconds))
        assert r.status_code == 200, r.text

    await report(1700)
    assert await told(hub, "lead9") == []
    await report(1800)
    await report(1830)
    assert (
        len(await told(hub, "lead9")) == 1
        and "eng9 has waited 30 min" in (await told(hub, "lead9"))[0]
    )
    assert await told(hub, "ayman") == []
    await report(7200)
    await report(7230)
    owner = await told(hub, "ayman")
    assert len(owner) == 1 and "120 min" in owner[0] and "whisper-server 0.7 GB" in owner[0]
    assert len(await told(hub, "lead9")) == 1
    await report(900)  # a younger job is the oldest for a while
    await report(7300)
    assert len(await told(hub, "lead9")) == 1 and len(await told(hub, "ayman")) == 1
    assert (
        await put(hub, h, metrics=METRICS)
    ).status_code == 200  # the queue moved: the episode is over
    await report(1900)
    assert len(await told(hub, "lead9")) == 2


async def test_two_reports_at_the_same_moment_tell_once(hub):
    h = hub.h(hub.admin)
    await make(hub, "eng9", ["hub:read", "hub:send"])
    for r in await asyncio.gather(*(put(hub, h, metrics=waiting(7200)) for _ in range(6))):
        assert r.status_code == 200, r.text
    assert len(await told(hub, "ayman")) == 1


async def test_a_notice_that_failed_is_tried_again_with_the_next_report(hub, monkeypatch):
    h = hub.h(hub.admin)
    await make(hub, "eng9", ["hub:read", "hub:send"])
    whole = service.system_posts.dispatch_owner

    async def broken(*a, **kw):
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(service.system_posts, "dispatch_owner", broken)
    with pytest.raises(RuntimeError):
        await put(hub, h, metrics=waiting(7200))
    monkeypatch.setattr(service.system_posts, "dispatch_owner", whole)
    assert (await put(hub, h, metrics=waiting(7230))).status_code == 200
    assert len(await told(hub, "ayman")) == 1


@pytest.mark.parametrize("ended", [True, False])
async def test_a_wait_at_night_waits_for_the_morning_and_rings_only_if_it_still_goes_on(on, ended):
    night = datetime.now(UTC).replace(hour=8, minute=0) + timedelta(
        days=1
    )  # to come: the hub's own loop leaves it
    h = on.h(on.admin)
    await make(on, "eng9", ["hub:read", "hub:send"])
    assert (await put(on, h, metrics=waiting(7200))).status_code == 200
    assert await pushes(on, night) == []
    assert (await put(on, h, metrics=METRICS if ended else waiting(9000))).status_code == 200
    assert await attention.release(on.db, night.replace(hour=14)) is not ended
