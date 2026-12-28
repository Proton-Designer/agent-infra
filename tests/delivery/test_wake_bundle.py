# ruff: noqa: F811
"""ROOM-RING-BUNDLE: the first room message rings at once; what follows inside the window (default 120 s, per agent overridable)
makes one trailing ring if still unread. What is urgent is never collected."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from hub.auth.deps import AuthContext
from hub.delivery import ladder, ring_retry
from hub.limits import get_limits
from hub.messages import service
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.delivery.test_ladder import E1, LEAD, dm, ready
from tests.delivery.test_wake import NTFY, body, restarted, rig, seen  # noqa: F401
from tests.mcp.conftest import parse, with_env

ROOM = "room-general"


async def member(rig, name: str, **wake) -> None:
    await rig.agent(name, {**NTFY, **wake})
    await rig.set_notify(ROOM, name, "mentions")


async def mention(rig, *names: str, sender: str = "sender") -> int:
    return await rig.say(sender, ROOM, mentions=list(names))


async def pass_(rig, seconds: float) -> None:
    rig.clock.advance(seconds)
    await rig.d.tick()


async def state(rig, key: str, value: str) -> None:
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES (?,?,'t')",
            (key, value),
        )


async def test_a_lone_mention_rings_at_once_and_a_burst_adds_one_trailing_ring(rig):
    await member(rig, "bob")
    await mention(rig, "bob")
    assert [body(p) for p in rig.posts] == ["1 new message in #general"]
    for _ in range(2):
        await pass_(rig, 45)
        await mention(rig, "bob")
    await pass_(rig, 20)  # 110 s: still inside the window
    assert len(rig.posts) == 1
    await pass_(rig, 11)
    assert [body(p) for p in rig.posts][1:] == ["2 new messages in #general"]
    await pass_(rig, 300)
    assert len(rig.posts) == 2


async def test_the_trailing_ring_opens_the_next_window(rig):
    await member(rig, "bob")
    await mention(rig, "bob")
    await pass_(rig, 30)
    await mention(rig, "bob")
    await pass_(rig, 91)  # the trailing ring of the first window
    await pass_(rig, 30)
    await mention(rig, "bob")
    assert len(rig.posts) == 2
    await pass_(rig, 91)
    assert len(rig.posts) == 3


async def test_collected_messages_read_before_the_window_ends_ring_nobody(rig):
    await member(rig, "bob")
    await mention(rig, "bob")
    rig.clock.advance(30)
    seq = await mention(rig, "bob")
    async with rig.hub.db.write() as c:  # it read them during its run
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id='bob'", (seq, ROOM)
        )
    await pass_(rig, 100)
    assert len(rig.posts) == 1
    await mention(rig, "bob")  # the window is over: at once again
    assert len(rig.posts) == 2


async def test_a_dm_inside_the_window_rings_at_once_and_takes_the_collected_along(rig):
    await member(rig, "bob", min_interval_s=10)
    await mention(rig, "bob")
    rig.clock.advance(20)
    await mention(rig, "bob")
    rig.clock.advance(20)
    await rig.say("sender", await rig.dm("sender", "bob"))
    assert [body(p) for p in rig.posts][1:] == ["2 new messages (2 rooms, 1 direct)"]
    await pass_(rig, 300)
    assert len(rig.posts) == 2


@pytest.mark.parametrize("urgent", ["owner", "requires_ack"])
async def test_the_owner_and_requires_ack_are_not_collected(rig, urgent):
    await member(rig, "bob", min_interval_s=10)
    await mention(rig, "bob")
    rig.clock.advance(20)
    if urgent == "owner":
        await mention(rig, "bob", sender="ayman")
    else:
        _, seq = await add_message(rig.hub, "sender", room=ROOM, mentions=["bob"])
        async with rig.hub.db.write() as c:
            await c.execute("UPDATE messages SET requires_ack=1 WHERE seq=?", (seq,))
        await rig.d.on_message(seq)
    assert len(rig.posts) == 2


async def test_window_0_is_the_old_behaviour(rig):
    await member(rig, "bob", min_interval_s=10)
    await state(rig, "ring_bundle_s", "0")
    await mention(rig, "bob")
    rig.clock.advance(20)
    await mention(rig, "bob")
    assert len(rig.posts) == 2


async def test_a_collected_wake_and_its_window_survive_a_restart(rig):
    await member(rig, "bob")
    await mention(rig, "bob")
    rig.clock.advance(30)
    fresh = restarted(rig)
    await fresh.on_message((await add_message(rig.hub, "sender", room=ROOM, mentions=["bob"]))[1])
    assert len(rig.posts) == 1  # the window outlived the first dispatcher
    rig.clock.advance(60)
    again = restarted(rig)
    await again.tick()
    assert len(rig.posts) == 1
    rig.clock.advance(31)
    await again.tick()
    await again.tick()
    assert len(rig.posts) == 2


async def test_one_agents_window_changes_without_touching_the_others(rig):
    await member(rig, "bob")
    await member(rig, "carol")
    await state(rig, "ring_bundle_s:bob", "300")
    await mention(rig, "bob", "carol")
    assert len(rig.posts) == 2
    rig.clock.advance(70)
    await mention(rig, "bob", "carol")
    await pass_(rig, 51)
    assert len(rig.posts) == 3  # carol's trailing ring, on the default
    await pass_(rig, 120)
    assert len(rig.posts) == 3
    await pass_(rig, 60)
    assert len(rig.posts) == 4


async def test_the_setting_order_is_agent_then_hub_then_120_and_nonsense_is_ignored(rig):
    db = rig.hub.db
    assert await ring_retry.bundle_s(db, "bob") == 120
    await state(rig, "ring_bundle_s", "30")
    assert await ring_retry.bundle_s(db, "bob") == 30
    for bad in ("soon", "-1", "999999", "nan"):
        await state(rig, "ring_bundle_s:bob", bad)
        assert await ring_retry.bundle_s(db, "bob") == 30, bad
    await state(rig, "ring_bundle_s:bob", "0")
    assert await ring_retry.bundle_s(db, "bob") == 0
    assert await ring_retry.bundle_s(db, "ayman") == 0  # his own wake never waits


async def test_a_recently_seen_agent_waits_the_longer_of_the_hold_and_the_window(rig):
    await member(rig, "bob")
    await rig.set_notify(ROOM, "bob", "all")
    await rig.say("sender", ROOM)
    rig.clock.advance(20)
    await seen(rig, "bob")
    await rig.say("sender", ROOM)
    await pass_(rig, 80)  # past the 75 s hold, inside the window
    assert len(rig.posts) == 1
    await pass_(rig, 21)
    assert len(rig.posts) == 2


async def test_a_short_window_still_keeps_the_floor_between_wakes(rig):
    await member(rig, "bob", min_interval_s=600)
    await state(rig, "ring_bundle_s", "10")
    await mention(rig, "bob")
    rig.clock.advance(5)
    await mention(rig, "bob")
    await pass_(rig, 300)
    assert len(rig.posts) == 1
    await pass_(rig, 301)
    assert len(rig.posts) == 2


@pytest.mark.parametrize("kind", ["first", "collected", "direct"])
async def test_the_ladders_doorbell_waits_the_window_only_for_a_collected_message(hub, kind):
    base = await ready(hub)
    async with hub.db.write() as c:
        for a in (E1, LEAD):
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, joined_at) VALUES ('room-general',?,'t')",
                (a,),
            )
        start = base.timestamp() - (60 if kind != "first" else -60)  # the dispatcher's window
        await c.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES (?,?,'t')",
            (f"{ring_retry.WINDOW_KEY}:{E1}", f"{start},{base.timestamp() + 120},w1"),
        )
        await c.execute(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok) VALUES ('w1',?,'tmux','x','t',1)",
            (E1,),
        )
    room = await dm(hub, LEAD, E1) if kind == "direct" else "room-general"
    await add_message(hub, LEAD, room=room, mentions=[E1])

    async def rung(after: float) -> bool:
        at = base + timedelta(seconds=after)
        async with hub.db.write() as c:  # the host has just seen it idle, and it has no channel
            await c.execute(
                "UPDATE team_member_state SET reported_at=? WHERE agent_id=?",
                (at.strftime("%Y-%m-%dT%H:%M:%S.000Z"), E1),
            )
        await ladder.sweep(hub.db, at)
        return bool(await hub.db.fetchall("SELECT 1 FROM ladder_doorbells WHERE agent_id=?", (E1,)))

    assert await rung(1) is (kind != "collected")
    assert await rung(122) is True


async def test_a_migrated_hub_has_the_owners_windows(hub):
    """Ayman, 2026-12-28: duet-persona and malachi 300 s, everyone else the default."""
    for agent, seconds in (("duet-persona", 300), ("malachi", 300), ("bob", 120)):
        assert await ring_retry.bundle_s(hub.db, agent) == seconds


def as_agent(agent: str) -> AuthContext:
    return AuthContext(
        agent_id=agent, kind="sdk_worker", tier="local", lifecycle="permanent", parent_id=None,
        scopes=frozenset({"hub:read", "hub:send"}), token_id="t",
    )  # fmt: skip


async def send_now(rig, sender: str, **kw) -> dict:
    ctx = as_agent(sender)
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, joined_at) VALUES (?,?,'t')",
            (ROOM, sender),
        )
    sent = await service.send_message(
        rig.hub.db, ctx, ROOM, "act on this", limits=get_limits(rig.hub.app.state), **kw
    )
    await rig.d.on_message(sent["seq"])
    return sent


async def test_now_skips_the_window_four_times_an_hour_and_then_says_it_was_capped(rig):
    await member(rig, "bob", min_interval_s=10)
    await mention(rig, "bob")  # opens the window
    for n in range(4):
        rig.clock.advance(11)
        sent = await send_now(rig, "sender", mentions=["bob"], ring_now=True)
        assert "now_capped" not in sent and len(rig.posts) == 2 + n
    rig.clock.advance(11)
    fifth = await send_now(rig, "sender", mentions=["bob"], ring_now=True)
    assert fifth["now_capped"] is True and len(rig.posts) == 5  # stored, and collected
    await pass_(rig, 120)
    assert len(rig.posts) == 6
    await rig.hub.make("other")  # the allowance is the sender's
    assert "now_capped" not in await send_now(rig, "other", mentions=["bob"], ring_now=True)


async def test_without_now_a_sent_message_is_batched_and_a_dm_uses_no_allowance(rig):
    await member(rig, "bob", min_interval_s=10)
    await mention(rig, "bob")
    rig.clock.advance(11)
    await send_now(rig, "sender", mentions=["bob"])
    assert len(rig.posts) == 1
    ctx = as_agent("sender")
    for _ in range(6):
        sent = await service.send_dm(
            rig.hub.db, ctx, "bob", "x", ring_now=True, limits=get_limits(rig.hub.app.state)
        )
        assert "now_capped" not in sent
    assert not await rig.hub.db.fetchall("SELECT 1 FROM messages WHERE ring_now=1")


@with_env
async def test_the_mcp_tool_and_rest_take_now_and_pass_the_cap_back(env):
    token = await env.agent("talker")
    await env.agent("bob")
    for a in ("talker", "bob"):
        async with env.app.state.db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, joined_at) VALUES ('room-general',?,'t')",
                (a,),
            )
    async with env.session("talker") as s:
        tool = next(t for t in (await s.list_tools()).tools if t.name == "send")
        said = tool.input_schema["properties"]["now"]["description"]
        assert "must act before the next few minutes" in said
        got = [
            parse(await s.call_tool("send", {"room": "#general", "text": f"m{i}", "now": True}))
            for i in range(5)
        ]
    assert ["now_capped" in g for g in got] == [False] * 4 + [True]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app), base_url="http://127.0.0.1:8700"
    ) as client:
        auth = {"Authorization": f"Bearer {token}"}
        r = await client.post(
            "/v1/rooms/room-general/messages", json={"body": "again", "now": True}, headers=auth
        )
        assert r.status_code == 201 and r.json()["now_capped"] is True
        r = await client.post(
            "/v1/dm/reviewer@/messages", json={"body": "x", "now": True}, headers=auth
        )
        assert r.status_code < 500, r.text


async def test_a_wake_that_failed_to_send_collects_nothing(rig):
    await member(rig, "bob", min_interval_s=10)
    answers = iter([500])

    def handler(req):
        rig.posts.append(req)
        return httpx.Response(next(answers, 200))

    rig.d._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await mention(rig, "bob")  # refused: no window to wait for
    rig.clock.advance(11)
    await mention(rig, "bob")
    assert len(rig.posts) == 2
    assert [r["ok"] for r in await rig.log("bob")] == [0, 1]
    rig.clock.advance(11)
    await mention(rig, "bob")  # the ring that did go out opens one
    assert len(rig.posts) == 2


@pytest.mark.parametrize(
    "ok,error,open_",
    [(1, None, True), (0, "pending", True), (0, "pane_busy", False), (0, "no_result", False)],
)
async def test_the_window_follows_the_wake_that_opened_it(rig, ok, error, open_):
    await state(rig, f"{ring_retry.WINDOW_KEY}:bob", "10.0,130.0,w1")
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO wake_log(id, agent_id, type, reason, at, ok, error) VALUES ('w1','bob','tmux','x','t',?,?)",
            (ok, error),
        )
    assert (await ring_retry.window(rig.hub.db, "bob") is not None) is open_
