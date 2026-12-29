# ruff: noqa: F811
"""TASK-229 over the real TASK-210 flow: a directive waits in its holder's briefing and in the digest until acknowledged, and nobody
else's."""

from __future__ import annotations

from datetime import UTC, datetime

from hub.delivery import briefing, digest
from tests.teams.test_directive_delivery import E1, LEAD, create, hub, setup  # noqa: F401


def mine(got: dict, did: str) -> list[str]:
    return [x for x in got["items"] if x.startswith(f"directive {did}")]


async def test_a_directive_waits_for_its_holder_only_until_acknowledged(hub):
    t = await setup(hub)
    d = await create(t)
    did = d["id"]
    got = await briefing.build(hub.db, LEAD)
    assert mine(got, did) == [f"directive {did} v1 waits for your acknowledgement"]
    assert "All pointers re-indexed" not in str(got)
    assert mine(await briefing.build(hub.db, E1), did) == []
    rows = {r["agent"]: r for r in (await digest.build(hub.db, at=datetime.now(UTC)))["agents"]}
    assert rows[LEAD]["directives_to_ack"] == 1

    # a chat connector is never asked to acknowledge: listed, but it does not "need an answer", and only until it is opened
    async with hub.db.write() as c:
        await c.execute("UPDATE goal_deliveries SET pull_only=1")
    got = await briefing.build(hub.db, LEAD)
    # it has no get_directive: the message the directive came with has the text
    (at,) = await hub.db.fetchall("SELECT message_id FROM goal_deliveries WHERE goal_id=?", (did,))
    how = f'get_history(room=ROOM, query="id:{at["message_id"]}")'
    assert mine(got, did) == [f"directive {did} v1 is yours (its text: {how})"]
    async with hub.db.write() as c:
        await c.execute("UPDATE goal_deliveries SET received_at='2026-11-26T00:00:00.000Z'")
    assert mine(await briefing.build(hub.db, LEAD), did) == []

    async with hub.db.write() as c:
        await c.execute("UPDATE goal_deliveries SET pull_only=0, received_at=NULL")
    r = await t.call(
        "lead",
        "POST",
        f"/v1/directives/{did}/ack",
        json={"version": 1, "plan": "index, then check"},
    )
    assert r.status_code == 200, r.text
    assert mine(await briefing.build(hub.db, LEAD), did) == []
