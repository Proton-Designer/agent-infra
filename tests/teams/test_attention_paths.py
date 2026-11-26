# ruff: noqa: F811
"""TASK-244 review: what rang Ayman with the dispatcher off must still ring with it on, unless the spec puts it in the digest.

Every path is raised through its real hub code, then handed to the real wake dispatcher. `RINGS` = rings off AND on.
`DIGEST` = rings off, and by design (a report or activity) waits in the digest on."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from hub.delivery.wake import WakeDispatcher
from hub.messages import attention, system_posts
from hub.teams import delivery, pipeline
from tests.delivery.test_wake import POLICY, public_dns
from tests.teams.conftest import hub  # noqa: F401
from tests.teams.test_directive_reports import LEAD, directive, setup

pytestmark = pytest.mark.asyncio
# The test's own clock, long past on purpose: whatever still reads the wall clock fails today, not on some later afternoon.
NOON = datetime(2020, 1, 15, 18, 0, tzinfo=UTC)  # 12:00 in Chicago


@pytest.fixture(params=[False, True], ids=["off", "on"])
def flag(request):
    attention.configure(request.param, 8, "23:00-07:00", "America/Chicago")
    yield request.param
    attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def phone(hub):
    """Give Ayman a wake and return (rings(): how many messages since the last call rang him)."""
    posts: list[httpx.Request] = []

    async def idle(*_args: object) -> None:
        return None

    # the app's own dispatcher runs on the wall clock and would judge each item first: only this test's dispatcher decides
    hub.app.state.wake.on_message = idle
    hub.app.state.wake.tick = idle

    def handler(req):
        posts.append(req)
        return httpx.Response(200)

    wake = {"type": "ntfy", "min_interval_s": 0, "target": {"url": "https://ntfy.example.com/x"}}
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
    clock = [NOON]
    d = WakeDispatcher(
        hub.db, hub.app.state.notifier, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=lambda: clock[0], default_tz="UTC", policy=POLICY, resolver=public_dns, max_per_hour=1000,
    )  # fmt: skip
    seen = [0]

    async def rings() -> int:
        top = await hub.db.fetchone("SELECT COALESCE(MAX(seq), 0) AS s FROM messages")
        new = await hub.db.fetchall(
            "SELECT seq FROM messages WHERE seq > ? AND seq <= ? ORDER BY seq", (seen[0], top["s"])
        )
        seen[0] = top["s"]
        got = 0
        for r in new:
            before = len(posts)
            clock[0] += timedelta(minutes=2)  # past the wake channel's own minimum gap
            # the setup's own HTTP calls left heartbeats stamped with the wall clock; a fresh one means "listening, no ring"
            async with hub.db.write() as c:
                await c.execute("DELETE FROM presence")
            await d.on_message(r["seq"])
            await d.tick()
            got += len(posts) > before
        return got

    await rings()  # history is not news
    return rings


async def test_a_directive_question_and_a_report_waiting_for_him_ring_off_and_on(hub, flag):
    t = await setup(hub)
    d = await directive(t)
    did, v = d["id"], d["version"]
    rings = await phone(hub)
    r = await t.call(
        "lead", "POST", f"/v1/directives/{did}/questions", json={"version": v, "questions": ["which db?"]}
    )  # fmt: skip
    assert r.status_code == 201, r.text
    assert await rings() == 1, "a question to him"
    report = {
        "version": v,
        "summary": "done",
        "items": [{"criterion": "t", "met": True, "evidence": "12 passed"}],
    }
    r = await t.call("lead", "POST", f"/v1/directives/{did}/reports", json=report)
    assert r.status_code == 201, r.text
    assert await rings() == 1, "a report waiting for his acceptance"


async def test_escalation_and_broken_bridges_ring_off_and_on(hub, flag):
    t = await setup(hub)
    d = await directive(t)
    rings = await phone(hub)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE goal_deliveries SET escalated_at='2020-01-15T00:00:00.000Z', pinged_at=NULL, acked_at=NULL"
            " WHERE goal_id=?",
            (d["id"],),
        )
    await delivery._ping(hub.db, hub.app.state, NOON)
    assert await rings() >= 1, "directive not acknowledged"
    for key, want in (
        ("public_exposure_failed", 1),
        ("email_bridge_auth", 1),
        ("slack_ring_expired", 1),
        ("public_exposure_recovered", 0 if flag else 1),  # DIGEST: nothing is broken
    ):
        async with hub.db.write() as c:
            await system_posts.insert_shared(c, key, at=attention._iso(NOON))
        assert await rings() == want, key


async def test_blockers_ring_and_reports_wait_for_the_digest(hub, flag):
    await setup(hub)
    rings = await phone(hub)
    for cls, alert, blocks in (
        (attention.INTERRUPT, "needs-you:x", True),
        (attention.REPORT, "pair_limit", False),
        (attention.REPORT, "doorbell_lapsed", False),
    ):
        await pipeline._owner_line(hub.db, hub.app.state, "a line", alert, cls)
        assert await rings() == (1 if blocks or not flag else 0), alert


async def test_one_agent_cannot_spend_the_day_and_another_agents_blocker_still_rings(hub):
    attention.configure(True, 8, "23:00-07:00", "America/Chicago")
    try:
        await setup(hub)
        ticks = [NOON]

        def clock():
            ticks[0] += timedelta(seconds=1)
            return ticks[0]

        d = WakeDispatcher(
            hub.db, hub.app.state.notifier, clock=clock, default_tz="UTC", policy=POLICY
        )

        def waiting(sender, task):
            return {"kind": "task_update", "sender_id": sender, "data": json.dumps({"task": task, "state": "input_required"})}  # fmt: skip

        got = [await d._owner_may(100 + n, waiting(LEAD, f"t{n}")) for n in range(10)]
        assert got == [True, True] + [False] * 8
        assert not await d._owner_may(200, waiting(LEAD, "t0"))  # the same task again
        assert (await attention.status(hub.db, NOON))["pushes"] == 2
        assert await d._owner_may(201, waiting("e1", "other"))  # somebody else's real blocker
        assert (await attention.status(hub.db, NOON))["held"] >= 8
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")
