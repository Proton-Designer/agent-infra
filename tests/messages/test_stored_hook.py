"""`stored`: writes of hub code that stand or fall with the message it posts (used when a card is posted again elsewhere)."""

from __future__ import annotations

import pytest

from hub.limits import get_limits
from hub.messages import service as messages
from hub.rooms.errors import HubError
from tests.teams.conftest import hub  # noqa: F401
from tests.teams.test_project_tasks import OWNER

pytestmark = pytest.mark.asyncio


async def post(hub, text="hello", **kw):  # noqa: F811
    return await messages.send_dm(
        hub.db, OWNER, "helper", text, limits=get_limits(hub.app.state), **kw
    )


async def everything(hub):  # noqa: F811
    """Every row that sending touches, without what differs by itself (ids and times)."""
    said = await hub.db.fetchall(
        "SELECT sender_id, kind, body, data, mentions, hop, requires_ack, cc, everyone, ring_now, card_event FROM messages ORDER BY seq"
    )
    n = {
        t: (await hub.db.fetchone(f"SELECT COUNT(*) n FROM {t}"))["n"]  # noqa: S608
        for t in ("tasks", "audit_log", "client_msgs", "rooms", "members")
    }
    return [tuple(r) for r in said], n


TASK = {"kind": "task", "task": True, "data": {"task": {"title": "Look", "spec": "Look"}}}


async def test_it_runs_once_in_the_write_that_stores_the_message_and_sees_its_task(hub):  # noqa: F811
    await hub.make("helper")
    seen = []

    async def note(c, mid):
        async with c.execute("SELECT state FROM tasks WHERE message_id=?", (mid,)) as cur:
            seen.append((mid, (await cur.fetchone())["state"]))
        await c.execute("UPDATE tasks SET priority='high' WHERE message_id=?", (mid,))

    sent = await post(hub, client_msg_id="once", stored=note, **TASK)
    again = await post(hub, client_msg_id="once", stored=note, **TASK)
    assert seen == [(sent["id"], "submitted")] and again["id"] == sent["id"]  # a repeat adds none
    r = await hub.db.fetchone("SELECT priority FROM tasks WHERE message_id=?", (sent["id"],))
    assert r["priority"] == "high"


async def test_when_it_fails_nothing_of_the_message_is_left(hub):  # noqa: F811
    await hub.make("helper")
    await post(hub, "first")
    before = await everything(hub)

    async def fail(c, mid):
        await c.execute("UPDATE tasks SET priority='high' WHERE message_id=?", (mid,))
        raise HubError(409, "changed meanwhile")

    with pytest.raises(HubError, match="changed meanwhile"):
        await post(hub, client_msg_id="again", stored=fail, **TASK)
    assert await everything(hub) == before
    assert (await post(hub, client_msg_id="again", **TASK))["id"]  # and it can be sent after all


async def test_an_ordinary_send_writes_the_same_with_and_without_it(hub):  # noqa: F811
    await hub.make("helper")

    async def nothing(c, mid):
        pass

    plain = await post(hub, "one")
    rows, n = await everything(hub)
    hooked = await post(hub, "one", stored=nothing)
    rows2, n2 = await everything(hub)
    assert rows2 == [*rows, rows[-1]] and set(plain) == set(hooked)
    assert {k: n2[k] - n[k] for k in n} == {**dict.fromkeys(n, 0), "audit_log": 1}
