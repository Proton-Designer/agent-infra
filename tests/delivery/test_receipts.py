"""TASK-183: read receipts for the owner's own messages (states, rooms, the explicit signal, the console endpoint)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.db.util import new_id, now
from hub.delivery import receipts
from hub.rooms.service import dm_room_id
from tests.console.test_console import login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio


async def dm(hub, agent: str, make: bool = True) -> str:
    if make:
        await hub.make(agent)
    room = dm_room_id("ayman", agent)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO rooms(id, name, kind, created_at) VALUES (?,?,?,?)",
            (room, None, "dm", now()),
        )
        for a in ("ayman", agent):
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,?,?)",
                (room, a, "member", now()),
            )
    return room


async def audit_row(hub, agent: str, action: str, at: str | None = None) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO audit_log(id, at, agent_id, action) VALUES (?,?,?,?)",
            (new_id(), at or now(), agent, action),
        )


async def read_to(hub, room: str, agent: str, seq: int) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq = MAX(last_read_seq, ?) WHERE room_id=? AND agent_id=?",
            (seq, room, agent),
        )


def one(r: dict, mid: str, agent: str) -> dict:
    return next(x for x in r["messages"][mid]["recipients"] if x["agent"] == agent)


async def test_dm_goes_sent_delivered_read_working_replied(hub):
    room = await dm(hub, "bob")
    mid, seq = await add_message(hub, "ayman", room=room, body="please do X")
    r = await receipts.for_room(hub.db, room)
    assert one(r, mid, "bob")["state"] == "sent" and r["working"] == []
    await receipts.record(hub.db, "delivered", seq, "bob")
    r = await receipts.for_room(hub.db, room)
    assert one(r, mid, "bob")["state"] == "delivered" and one(r, mid, "bob")["delivered_at"]
    await read_to(hub, room, "bob", seq)  # a cursor move is a read, whichever path made it
    await audit_row(hub, "bob", "mcp.read_inbox")  # reading the inbox is not "working"
    r = await receipts.for_room(hub.db, room)
    assert (
        one(r, mid, "bob")["state"] == "read"
        and one(r, mid, "bob")["read_at"]
        and r["working"] == []
    )
    await audit_row(hub, "bob", "mcp.send")  # real activity after reading
    r = await receipts.for_room(hub.db, room)
    assert one(r, mid, "bob")["state"] == "working" and r["working"] == ["bob"]
    later = datetime.now(UTC) + timedelta(seconds=receipts.WORKING_FRESH_S + 60)
    r = await receipts.for_room(
        hub.db, room, now=later.timestamp()
    )  # idle for 10+ minutes: back to "Read"
    assert one(r, mid, "bob")["state"] == "read" and r["working"] == []
    await add_message(hub, "bob", room=room, body="done")
    r = await receipts.for_room(hub.db, room)
    assert (
        one(r, mid, "bob")["state"] == "replied"
        and one(r, mid, "bob")["replied_at"]
        and r["working"] == []
    )


async def test_a_wake_counts_as_delivered_and_a_busy_heartbeat_alone_is_not_working(hub):
    room = await dm(hub, "carol")
    mid, _ = await add_message(hub, "ayman", room=room)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok) VALUES (?,?,?,?,?,1)",
            (new_id(), "carol", "node", "dm", now()),
        )
    assert one(await receipts.for_room(hub.db, room), mid, "carol")["state"] == "delivered"
    async with hub.db.write() as c:  # a failed or suppressed wake does not
        await c.execute("DELETE FROM wake_log")
        await c.execute(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok) VALUES (?,?,?,?,?,0)",
            (new_id(), "carol", "node", "dm", now()),
        )
        await c.execute(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok) VALUES (?,?,?,?,?,1)",
            (new_id(), "carol", "suppressed", "dm", now()),
        )
    assert one(await receipts.for_room(hub.db, room), mid, "carol")["state"] == "sent"


async def test_room_message_counts_readers_and_lists_who(hub):
    room = "room-general"
    for a in ("p1", "p2", "p3"):
        await hub.make(a)
        async with hub.db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,?,?)",
                (room, a, "member", now()),
            )
    mid, seq = await add_message(hub, "ayman", room=room, body="team: status?")
    await read_to(hub, room, "p1", seq)
    await read_to(hub, room, "p2", seq)
    r = await receipts.for_room(hub.db, room)
    e = r["messages"][mid]
    assert (
        e["read"] == 2 and e["total"] == r["total"] and e["total"] >= 3 and e["read"] < e["total"]
    )
    assert {x["agent"] for x in e["recipients"] if x["read_at"]} >= {"p1", "p2"}
    assert "ayman" not in {x["agent"] for x in e["recipients"]}  # the owner is not a recipient
    assert "team: status?" not in json.dumps(r)  # receipts never carry message content


async def test_only_the_owners_own_messages_get_receipts(hub):
    room = await dm(hub, "dave")
    mid_b, _ = await add_message(hub, "dave", room=room, body="hi from dave")
    r = await receipts.for_room(hub.db, room)
    assert r["messages"] == {} and mid_b not in r["messages"]


async def test_explicit_working_signal_rest_identity_from_the_token(hub):
    tok_e = await hub.make("erin")
    room = await dm(hub, "erin", make=False)
    tok_f = await hub.make("frank")  # not a member of the DM
    mid, _ = await add_message(hub, "ayman", room=room)
    r = await hub.client.post(
        f"/v1/messages/{mid}/working", headers={"Authorization": f"Bearer {tok_f}"}
    )
    assert r.status_code == 404  # cannot even see that message
    r = await hub.client.post(
        f"/v1/messages/{mid}/working", headers={"Authorization": f"Bearer {tok_e}"}
    )
    assert r.status_code == 200 and r.json()["working_on"] == mid
    got = one(await receipts.for_room(hub.db, room), mid, "erin")
    assert got["state"] == "working" and got["read_at"]  # an explicit signal implies read
    assert not [
        e
        for e in await hub.db.fetchall("SELECT agent_id FROM receipt_events")
        if e["agent_id"] == "frank"
    ]


async def test_record_is_idempotent_and_ignores_non_members(hub):
    room = await dm(hub, "gina")
    _, seq = await add_message(hub, "ayman", room=room)
    await receipts.record(hub.db, "delivered", seq, "gina")
    await receipts.record(hub.db, "delivered", seq, "gina")
    await receipts.record(hub.db, "delivered", seq, "not-a-member")
    rows = await hub.db.fetchall("SELECT agent_id FROM receipt_events WHERE kind='delivered'")
    assert [r["agent_id"] for r in rows] == ["gina"]


async def test_fingerprint_changes_when_a_cursor_moves(hub):
    room = await dm(hub, "hank")
    _, seq = await add_message(hub, "ayman", room=room)
    before = await receipts.fingerprint(hub.db)
    await read_to(hub, room, "hank", seq)
    assert await receipts.fingerprint(hub.db) != before


async def test_console_endpoint_is_owner_only_and_content_free(hub):
    room = await dm(hub, "ivy")
    _, seq = await add_message(hub, "ayman", room=room, body="secret plan")
    await read_to(hub, room, "ivy", seq)
    anon = await hub.client.get(f"/dashboard/receipts?room={room}")
    assert anon.status_code in (302, 303, 401, 403)
    c = await login(hub)
    r = await c.get(f"/dashboard/receipts?room={room}")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1 and next(iter(body["messages"].values()))["state"] == "read"
    assert "secret plan" not in r.text


async def test_a_push_stream_records_delivery_for_any_sender_not_only_the_owner(hub):
    """TASK-185: the red-team scorer needs a receipt for a canary from `redteam`, so every pushed message is recorded."""
    import asyncio
    import contextlib

    from hub.auth.deps import AuthContext
    from hub.delivery import stream as stream_mod

    await hub.make("a")
    await hub.make("b")
    row = await hub.db.fetchone("SELECT t.id AS token_id FROM tokens t WHERE t.agent_id='a'")
    ctx = AuthContext(
        "a", "sdk_worker", "local", "permanent", None, frozenset({"hub:read"}), row["token_id"]
    )
    gen = stream_mod.frames(
        hub.db, hub.app.state.notifier, hub.app.state.presence, ctx, "sse", None
    )
    assert (await gen.__anext__())[1] == "hello"
    _, seq = await add_message(hub, "b", body="from a peer", publish_to=["a"])
    while True:
        fid, event, _d = await gen.__anext__()
        if event == "message":
            break
    nxt = asyncio.ensure_future(
        gen.__anext__()
    )  # the record runs when the consumer asks for the next frame
    await asyncio.sleep(0.3)
    nxt.cancel()
    with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
        await nxt
    rows = await hub.db.fetchall("SELECT agent_id, kind, seq FROM receipt_events")
    assert [(r["agent_id"], r["kind"], r["seq"]) for r in rows] == [("a", "delivered", seq)]
    await gen.aclose()


async def test_the_reaper_prunes_old_receipts(hub):
    from hub.delivery import reaper

    room = await dm(hub, "old1")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO receipt_events(room_id, agent_id, kind, seq, at) VALUES (?,?,?,1,?)",
            (room, "old1", "read", "2020-01-01T00:00:00.000Z"),
        )
        await c.execute(
            "INSERT INTO receipt_events(room_id, agent_id, kind, seq, at) VALUES (?,?,?,2,?)",
            (room, "old1", "read", now()),
        )
    await reaper.reap_once(hub.db, hub.app.state.notifier)
    assert [r["seq"] for r in await hub.db.fetchall("SELECT seq FROM receipt_events")] == [2]


async def test_the_rest_long_poll_records_delivery_hub_channel_uses_it(hub):
    """TASK-185: hub_channel pushes by long-polling GET /v1/inbox, so that route must leave a delivered receipt."""
    tok = await hub.make("chan")
    room = await dm(hub, "chan", make=False)
    _, seq = await add_message(hub, "ayman", room=room, body="canary")
    r = await hub.client.get(
        "/v1/inbox", params={"since": 0, "wait": 0}, headers={"Authorization": f"Bearer {tok}"}
    )
    assert r.status_code == 200 and [m["seq"] for m in r.json()["messages"]] == [seq]
    ev = await hub.db.fetchall("SELECT agent_id, kind, seq FROM receipt_events")
    assert [(e["agent_id"], e["kind"], e["seq"]) for e in ev] == [("chan", "delivered", seq)]
    assert (
        one(
            await receipts.for_room(hub.db, room),
            (await hub.db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,)))["id"],
            "chan",
        )["state"]
        == "delivered"
    )
