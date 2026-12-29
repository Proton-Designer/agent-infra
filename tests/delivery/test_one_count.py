"""ONE COUNT: whatever says "N for you" says the same N; what was said to somebody else in a room the agent hears everything in is not
one of them, and stays readable. A message that is being pushed right now is not counted yet. A read that leaves something out marks
nothing read that it did not return."""
# ruff: noqa: F811  (pytest fixtures imported from the sibling wake test modules)

import json
from types import SimpleNamespace

import pytest

from hub.db.util import now
from hub.delivery import briefing, receipts, unread
from hub.delivery.inbox import fetch_inbox, peek_counts
from hub.delivery.notify import Notifier
from hub.mcp.tools import _read
from tests.delivery.conftest import add_message
from tests.delivery.test_received import mid
from tests.delivery.test_wake import rig  # noqa: F401

ME = "bob"
ROOM = "room-general"


async def reads(rig, *, mentions_only=False, scoped=False, limit=20, room=None, mark=True):
    """What read_inbox (or wait_for_message, `scoped`) returns, marked as those do."""
    state = SimpleNamespace(db=rig.hub.db, notifier=Notifier())
    who = SimpleNamespace(agent_id=ME, tier="local")
    got = await _read(state, who, limit, room, mentions_only, mark, scoped)  # type: ignore[arg-type]
    return [m["seq"] for m in got["messages"]]


async def poll(rig, token, **params):
    r = await rig.hub.client.get("/v1/inbox", params=params, headers=rig.hub.h(token))
    return [m["seq"] for m in r.json()["messages"]]


async def counts(rig, token):
    """Every place an agent learns from how much is for it. Nothing is marked."""
    head = rig.hub.h(token)
    peek = (await rig.hub.client.get("/v1/inbox/peek", headers=head)).json()
    summary = (await briefing.build(rig.hub.db, ME))["summary"]
    return {
        "hooks (peek)": peek["for_me"],
        "idle doorbell": len(await poll(rig, token, mentions_only=True, nudge=True, since=0)),
        "session start": len(await poll(rig, token, mentions_only=True, nudge=True)),
        "wait_for_message": len(await reads(rig, scoped=True, mark=False)),
        "briefing": 0 if summary.startswith("Nothing") else int(summary.split()[0]),
    }


POSTS = {  # what is posted in a room -> for how many it counts, and may a push client get it (members.notify)
    "to another agent": ({"mentions": ["carol"]}, 0),
    "to nobody": ({}, 0),
    "to me": ({"mentions": [ME]}, 1),
    "ayman's own, to nobody": ({"sender": "ayman"}, 1),
}


@pytest.mark.parametrize("notify", ["all", "mentions"])
@pytest.mark.parametrize("addressing", ["shadow", "on"])
@pytest.mark.parametrize("what", POSTS)
async def test_every_count_of_what_is_for_me_is_the_same(rig, what, addressing, notify):
    token = await rig.hub.make(ME)
    await rig.hub.make("carol")
    await rig.set_notify(ROOM, ME, notify)
    await mode(rig, addressing)
    kw, n = POSTS[what]
    _, seq = await add_message(rig.hub, **({"sender": "sender", "room": ROOM} | kw))  # type: ignore[arg-type]
    got = await counts(rig, token)
    assert set(got.values()) == {n}, got
    # what the nudge announced is there when the agent looks the way it is told to
    assert (seq in await reads(rig, mentions_only=True, mark=False)) >= bool(n)
    assert await reads(rig) == [seq]  # and everything is readable
    assert set((await counts(rig, token)).values()) == {0}


async def test_a_push_client_still_hears_its_whole_team_room(rig):
    """TASK-172 stands: hub_channel asks without `nudge`."""
    token = await rig.hub.make(ME)
    await rig.set_notify(ROOM, ME, "all")
    _, seq = await add_message(rig.hub, "sender", room=ROOM)
    assert await poll(rig, token, mentions_only=True, since=0) == [seq]


async def mode(rig, value):
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('room_addressing_mode',?,'t')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (value,),
        )


# ------------------------------------------------------------------------------- a push that is on its way
async def channel(rig, token, registered=True):
    r = await rig.hub.client.put(
        "/v1/agents/me/channel", json={"wanted": True, "registered": registered},
        headers=rig.hub.h(token),
    )  # fmt: skip
    assert r.status_code == 200


async def earlier(rig, seq, seconds):
    """Everything about this message, sending and pushing, happened that much earlier."""
    async with rig.hub.db.write() as c:
        for sql in (
            "UPDATE messages SET created_at=strftime('%Y-%m-%dT%H:%M:%fZ', created_at, ?) WHERE seq=?",
            "UPDATE receipt_events SET at=strftime('%Y-%m-%dT%H:%M:%fZ', at, ?) WHERE seq=?",
        ):
            await c.execute(sql, (f"-{seconds} seconds", seq))


@pytest.mark.parametrize("sender", ["sender", "ayman"])
async def test_a_message_pushed_a_moment_ago_is_counted_only_when_it_did_not_show_up(rig, sender):
    token = await rig.hub.make(ME)
    await channel(rig, token)
    _, seq = await add_message(rig.hub, sender, room=await rig.dm(sender, ME))
    assert await poll(rig, token, mentions_only=True, since=0) == [seq]  # the channel gets it
    nudges = ("hooks (peek)", "idle doorbell")
    got = await counts(rig, token)
    assert [got[n] for n in nudges] == [0, 0]
    assert await peek_counts(rig.hub.db, ME, with_top=True) == {"for_me": 0, "from_ayman": 0, "unread": 1}  # fmt: skip
    assert not await rig.hub.db.fetchone("SELECT 1 FROM hub_state WHERE key LIKE 'displayed:%'")
    await earlier(rig, seq, 15)
    got = await counts(rig, token)
    assert [got[n] for n in nudges] == [1, 1]
    peek = await peek_counts(rig.hub.db, ME, with_top=True)
    assert (peek["from_ayman"], peek["top"]) == (int(sender == "ayman"), seq)
    shown = await mid(rig, seq)
    peek = await rig.hub.client.get(f"/v1/inbox/peek?shown={shown}", headers=rig.hub.h(token))
    assert peek.json()["for_me"] == 0


async def test_an_older_message_pushed_only_now_gets_its_moment_too(rig):
    """The channel was away for a minute; it has just been handed what came meanwhile."""
    token = await rig.hub.make(ME)
    _, seq = await add_message(rig.hub, "sender", room=await rig.dm("sender", ME))
    await earlier(rig, seq, 60)
    await channel(rig, token)
    assert (await peek_counts(rig.hub.db, ME))["for_me"] == 1
    await receipts.record(rig.hub.db, "delivered", seq, ME)
    assert (await peek_counts(rig.hub.db, ME))["for_me"] == 0


@pytest.mark.parametrize("why", ["no-channel", "not-registered", "gone-quiet"])
async def test_without_a_live_channel_nothing_is_held_out(rig, why):
    token = await rig.hub.make(ME)
    if why != "no-channel":
        await channel(rig, token, registered=why != "not-registered")
    if why == "gone-quiet":
        async with rig.hub.db.write() as c:
            await c.execute(
                "UPDATE hub_state SET updated_at='2026-01-01T00:00:00.000Z' WHERE key LIKE 'channel:%'"
            )
    await add_message(rig.hub, "sender", room=await rig.dm("sender", ME))
    got = await counts(rig, token)
    assert set(got.values()) == {1}, got


async def test_a_waiting_doorbell_looks_again_when_the_moment_is_over(rig, monkeypatch):
    from hub.delivery import channel_state

    monkeypatch.setattr(channel_state, "SETTLE_S", 1)
    token = await rig.hub.make(ME)
    await channel(rig, token)
    _, seq = await add_message(rig.hub, "sender", room=await rig.dm("sender", ME))
    assert await poll(rig, token, mentions_only=True, nudge=True, wait=0) == []
    assert await poll(rig, token, mentions_only=True, nudge=True, wait=5) == [seq]


# ------------------------------------------------------------------------------- a read that leaves something out
async def plain(rig):
    got = await fetch_inbox(rig.hub.db, ME, since=None, room=None, mentions_only=False, limit=100)
    return [m["seq"] for m in got]


@pytest.mark.parametrize("addressing,notify", [("shadow", "mentions"), ("on", "all")])
@pytest.mark.parametrize("scoped", [False, True], ids=["read_inbox", "wait_for_message"])
async def test_a_mentions_only_read_leaves_what_it_did_not_return_unread(
    rig, addressing, notify, scoped
):
    token = await rig.hub.make(ME)
    await rig.set_notify(ROOM, ME, notify)
    await mode(rig, addressing)
    _, before = await add_message(rig.hub, "sender", room=ROOM)
    _, tagged = await add_message(rig.hub, "sender", room=ROOM, mentions=[ME])
    _, after = await add_message(rig.hub, "sender", room=ROOM)
    assert await reads(rig, mentions_only=True, scoped=scoped) == [tagged]
    assert {before, after} <= set(await plain(rig))
    assert (await peek_counts(rig.hub.db, ME))["unread"] == 3
    # what it did return is over: not counted, rung or returned by such a read again
    assert set((await counts(rig, token)).values()) == {0}
    assert await reads(rig, mentions_only=True) == []
    _, later = await add_message(rig.hub, "sender", room=ROOM, mentions=[ME])
    assert await reads(rig, mentions_only=True) == [later]
    assert {before, after} <= set(await reads(rig))
    assert await plain(rig) == []


async def test_with_nothing_left_out_the_room_is_simply_read(rig):
    await rig.hub.make(ME)
    for _ in range(3):
        await add_message(rig.hub, "sender", room=ROOM, mentions=[ME])
    assert len(await reads(rig, mentions_only=True)) == 3
    assert await plain(rig) == []


async def test_a_page_of_old_room_posts_does_not_hide_the_new_ones(rig):
    """The cursor cannot pass the routine update, so what was returned behind it must not come back on every read."""
    await rig.hub.make(ME)
    await rig.set_notify(ROOM, ME, "all")
    _, routine = await add_message(rig.hub, "sender", room=ROOM, kind="task_update")
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET data=? WHERE seq=?", (json.dumps({"state": "working"}), routine)
        )
    seen = []
    for _ in range(3):
        posts = [(await add_message(rig.hub, "sender", room=ROOM))[1] for _ in range(5)]
        assert await reads(rig, mentions_only=True, limit=5) == posts
        seen += posts
    assert await plain(rig) == [routine, *seen]  # the update was never returned, so it is unread
    assert not await rig.d.wake_unread(ME)  # but nothing rings again for what was returned


async def test_a_long_message_returned_before_comes_back_as_a_line(rig):
    await rig.hub.make(ME)
    await add_message(rig.hub, "sender", room=ROOM)
    await add_message(rig.hub, "sender", room=ROOM, mentions=[ME], body="y" * 500)
    await reads(rig, mentions_only=True)
    got = await fetch_inbox(rig.hub.db, ME, since=None, room=None, mentions_only=False, limit=9)
    assert got[1]["content"].startswith("[already returned to you: get_message(")


async def test_aymans_message_read_that_way_says_read_in_his_chat(rig):
    await rig.hub.make(ME)
    await add_message(rig.hub, "sender", room=ROOM)
    ident, his = await add_message(rig.hub, "ayman", room=ROOM)
    assert await reads(rig, mentions_only=True) == [his]
    got = await receipts.for_room(rig.hub.db, ROOM, message_id=ident)
    [me] = [r for r in got["messages"][ident]["recipients"] if r["agent"] == ME]
    assert me["state"] == "read"


async def test_the_alarm_believes_a_mentions_only_read(rig):
    await rig.hub.make(ME)
    await add_message(rig.hub, "sender", room=ROOM)
    await add_message(rig.hub, "sender", room=ROOM, mentions=[ME])
    assert await unread._unread(rig.hub.db, ME, "")
    await reads(rig, mentions_only=True)
    assert not await unread._unread(rig.hub.db, ME, "")


async def test_what_waits_for_the_usage_window_does_not_hold_the_cursor(rig):
    """Its release notice names it (quota.release)."""
    await rig.hub.make(ME)
    ident, held = await add_message(rig.hub, "sender", room=ROOM, mentions=[ME])
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO quota_holds(agent_id, seq, message_id, sender_id, release_at, created_at) VALUES (?,?,?,'sender','9999',?)",
            (ME, held, ident, now()),
        )
    _, second = await add_message(rig.hub, "sender", room=ROOM, mentions=[ME])
    assert await reads(rig, mentions_only=True) == [second]
    assert await plain(rig) == []


async def test_what_admission_control_mutes_does_not_hold_the_cursor(rig, monkeypatch):
    """No read_inbox would ever return it (TASK-230), so the room would count as unread for good."""
    from hub.delivery import admission

    monkeypatch.setattr(admission, "ON", True)
    await rig.hub.make(ME)
    await rig.set_notify(ROOM, ME, "mentions")
    await add_message(rig.hub, "sender", room=ROOM)
    _, tagged = await add_message(rig.hub, "sender", room=ROOM, mentions=[ME])
    assert await reads(rig, mentions_only=True) == [tagged]
    row = await rig.hub.db.fetchone(
        "SELECT last_read_seq FROM members WHERE agent_id=? AND room_id=?", (ME, ROOM)
    )
    assert row["last_read_seq"] == tagged
