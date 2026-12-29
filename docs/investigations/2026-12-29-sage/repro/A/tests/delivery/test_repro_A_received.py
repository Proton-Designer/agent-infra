# ruff: noqa: F811
"""Investigator A repro (items 1, 2, 7). Each test asserts what SHOULD hold; `HOLDS` ones pass on main, the rest fail there."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from hub.delivery import receipts, unread
from hub.delivery.inbox import record_displayed
from hub.delivery.wake import WakeDispatcher
from hub.mcp.tools import _read
from hub.messages import attention, system_posts
from tests.delivery.test_ring_dm_now import TMUX, tried
from tests.delivery.test_unread_alarm import dm, sweep, told
from tests.delivery.test_wake import NTFY, POLICY, public_dns, rig, seen  # noqa: F401
from tests.delivery.test_wake_github import WAKE as GITHUB
from tests.delivery.test_wake_github import _duet, gh  # noqa: F401
from tests.delivery.test_wake_webhook import _halford, wh  # noqa: F401


async def stamp(rig, seq):
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET created_at=? WHERE seq=?",
            (rig.clock().strftime("%Y-%m-%dT%H:%M:%S.000Z"), seq),
        )


async def mid(rig, seq):
    return (await rig.hub.db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,)))["id"]


def who(agent):
    return SimpleNamespace(agent_id=agent, tier="local")


async def scoped_read(rig, agent):
    """wait_for_message(timeout_s=0) with no room, HUB_COMMS_V2_SCOPED_WAIT on (it is on live: the tool text says so)."""
    state = SimpleNamespace(db=rig.hub.db)
    return await _read(state, who(agent), 20, None, False, True, scoped=True)


# ------------------------------------------------------------------ item 1: the alarm says "not read" of what was read
async def test_1a_room_mention_read_with_wait_for_message_is_no_outage(rig):
    await rig.agent("bob", None)
    seq = await rig.say("sender", "room-general", mentions=["bob"])
    await stamp(rig, seq)
    got = await scoped_read(rig, "bob")
    assert [m["seq"] for m in got["messages"]] == [seq] and got["marked_read"] is True
    rig.clock.advance(1000)
    await sweep(rig)
    assert await told(rig) == []


async def test_1b_that_false_outage_then_hides_a_real_one(rig):
    await rig.agent("bob", None)
    seq = await rig.say("sender", "room-general", mentions=["bob"])
    await stamp(rig, seq)
    await scoped_read(rig, "bob")
    rig.clock.advance(1000)
    await sweep(rig)
    before = len(await told(rig))
    rig.clock.advance(6 * 3600)
    room = await rig.dm("ayman", "bob")
    await stamp(rig, await rig.say("ayman", room))
    rig.clock.advance(6 * 3600)
    await sweep(rig)
    assert len(await told(rig)) > before  # Ayman's own DM unread for 6 h


@pytest.mark.parametrize("how", ["reply", "ack", "working_on"])
async def test_1c_an_answered_message_is_not_unread(rig, how):
    room, seq = await dm(rig)
    if how == "reply":
        await rig.say("bob", room)
    elif how == "working_on":
        await receipts.working_on(rig.hub.db, "bob", await mid(rig, seq))
    else:
        async with rig.hub.db.write() as c:
            await c.execute(
                "INSERT INTO acks(message_id, agent_id, at) VALUES (?,?,'x')", (await mid(rig, seq), "bob")
            )
    rig.clock.advance(1000)
    await sweep(rig)
    assert [t for t in await told(rig) if "bob" in t] == []


# ------------------------------------------------------------------ item 1: real silence the alarm does not see
async def test_1d_a_reply_in_my_thread_unread_is_an_outage(rig):
    from tests.delivery.conftest import add_message

    await rig.agent("bob", None)
    root = await rig.say("bob", "room-general")
    _, seq = await add_message(rig.hub, "sender", room="room-general")
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE messages SET thread_root=? WHERE seq=?", (await mid(rig, root), seq))
    await stamp(rig, seq)
    rig.clock.advance(1000)
    await sweep(rig)
    assert len(await told(rig)) == 1


@pytest.mark.parametrize("hours", [5, 25], ids=["HOLDS-5h", "25h"])
async def test_1e_silence_that_outlasts_a_pause_is_told_after_it(rig, hours):
    quiet = {**NTFY, "quiet_hours": {"start": "00:00", "end": "23:59", "tz": "UTC"}}
    await dm(rig, "bob", quiet)
    for _ in range(hours):  # held
        rig.clock.advance(3600)
        await sweep(rig)
    assert await told(rig) == []
    await rig.set_wake("bob", NTFY)  # the hold ends
    rig.clock.advance(60)
    await sweep(rig)
    assert len(await told(rig)) == 1


async def test_1f_a_lapse_only_in_the_digest_does_not_silence_the_push(rig):
    """doorbell_lapsed is class REPORT (no push); the unread alarm counts it as `told`."""
    await dm(rig)
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('wake_rings', ?, 'x')",
            ('{"lapsed": {"bob": {"at": 1}}}',),
        )
    rig.clock.advance(1000)
    await sweep(rig)
    assert len(await told(rig)) == 1


async def quiet_sweep(rig):
    """The sweep without the app's own (unconfigured) dispatcher hearing of the alert: rig.d is the one under test."""
    from tests.delivery.test_unread_alarm import CFG

    await unread.sweep(rig.hub.db, None, CFG, rig.clock())


async def owner_push(rig, status):
    posts = []

    def handler(req):
        posts.append(req)
        return httpx.Response(handler.status)

    handler.status = status
    rig.d._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await rig.set_wake("ayman", NTFY)
    return posts, handler


async def test_1g_an_alert_whose_push_failed_is_tried_again(rig):
    posts, handler = await owner_push(rig, 500)
    await dm(rig)
    rig.clock.advance(1000)
    await quiet_sweep(rig)
    row = await rig.hub.db.fetchone(
        "SELECT MAX(seq) AS s FROM messages WHERE room_id=?", (system_posts.OWNER_ROOM,)
    )
    await rig.d.on_message(row["s"])
    assert len(posts) == 1 and [r["error"] for r in await rig.log("ayman")] == ["http_500"]
    assert (await unread.outages(rig.hub.db))["bob"]["alerted"] is True  # it believes he knows
    handler.status = 200
    for _ in range(24):
        rig.clock.advance(3600)
        await rig.d.tick()
        await quiet_sweep(rig)
    assert len(posts) > 1


@pytest.mark.parametrize("budget", [8, 0], ids=["HOLDS-budget-left", "budget-spent"])
async def test_1h_the_alarm_is_pushed_whatever_else_rang_today(rig, budget):
    attention.configure(True, budget, "23:00-07:00", "America/Chicago")
    try:
        posts, _ = await owner_push(rig, 200)
        rig.clock.advance(6 * 3600)  # 12:00 in Chicago
        await dm(rig)
        rig.clock.advance(1000)
        await quiet_sweep(rig)
        row = await rig.hub.db.fetchone(
            "SELECT MAX(seq) AS s FROM messages WHERE room_id=?", (system_posts.OWNER_ROOM,)
        )
        await rig.d.on_message(row["s"])
        assert len(posts) == 1
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def test_1i_a_lapse_over_room_chatter_does_not_hide_a_dm(gh):
    """1f by the real path: the lapse is about room posts, is not pushed, and then stands for the DM."""
    from tests.delivery.test_wake_github import _ops

    gh.d.retry_schedule = ()
    await _duet(gh)
    await gh.set_notify("room-general", "duet", "all")
    await gh.say("sender", "room-general")
    for _ in range(3):
        gh.clock.advance(21 * 60)
        await gh.d.tick()
    assert len(await _ops(gh, "doorbell_lapsed")) == 1
    room = await gh.dm("ayman", "duet")
    await stamp(gh, await gh.say("ayman", room))
    gh.clock.advance(1000)
    await sweep(gh)
    assert len(await _ops(gh, "unread_alarm")) == 1


# ------------------------------------------------------------------ item 2: rings for what the session already showed
@pytest.mark.parametrize("path", ["held", "wake_unread"])
async def test_2a_a_displayed_message_is_not_rung_again(rig, path):
    await rig.agent("bob", TMUX, machine="mini")
    room = await rig.dm("sender", "bob")
    await seen(rig, "bob")
    seq = await rig.say("sender", room)
    assert [e for _, e in await tried(rig, "bob")] == ["recently_seen"]
    await record_displayed(rig.hub.db, "bob", [await mid(rig, seq)])
    rig.clock.advance(80)
    if path == "held":
        await rig.d.tick()
    else:
        await rig.d.wake_unread("bob")
    assert [t for t, _ in await tried(rig, "bob")] == ["suppressed"]


@pytest.mark.parametrize("posted", [False, True], ids=["HOLDS-silent", "made-any-call"])
async def test_2b_any_call_by_a_cloud_agent_does_not_stop_the_retries(gh, posted):
    """The opposite error: a heartbeat (any tool call, a send) counts as `read`, so retry and lapse stop with mail unread."""
    room = await _duet(gh)
    await gh.say("sender", room)
    gh.clock.advance(60)
    if posted:
        await seen(gh, "duet", 0)  # it posted something; it has not read
    await gh.d.tick()
    gh.clock.advance(300)  # past the schedule's 180 s and this fixture's 300 s floor
    await gh.d.tick()
    assert len(gh.calls) == 2


# ------------------------------------------------------------------ item 7: cloud agents still rung late, or never
async def test_7a_a_webhook_agent_seen_recently_is_rung_at_once(wh):
    room = await _halford(wh)
    await seen(wh, "halford")
    await wh.say("sender", room)
    assert len(wh.calls) == 1


async def test_7b_a_thread_reply_to_a_cloud_agent_rings_at_once(gh):
    from tests.delivery.conftest import add_message

    await _duet(gh)
    root = await gh.say("duet", "room-general")
    await seen(gh, "duet")
    _, seq = await add_message(gh.hub, "sender", room="room-general")
    async with gh.hub.db.write() as c:
        await c.execute("UPDATE messages SET thread_root=? WHERE seq=?", (await mid(gh, root), seq))
    await gh.d.on_message(seq)
    assert len(gh.calls) == 1


async def test_7c_a_dm_while_it_waits_on_one_room_is_still_rung(gh):
    """wait_for_message(room=X) listens to the agent but returns only room X: the DM is written off as `listening`."""
    from hub.agents import service

    token = (await service.create_permanent(
        gh.hub.db, "test", id="cloudy", kind="claude_app", tier="public",
        scopes=["hub:read", "hub:send"], wake=GITHUB,
    )).token  # fmt: skip
    room = await gh.dm("sender", "cloudy")
    waiting = asyncio.create_task(
        gh.hub.client.get("/v1/inbox?wait=1&room=room-general", headers=gh.hub.h(token))
    )
    while not gh.hub.app.state.notifier.is_listening("cloudy"):  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    await gh.say("sender", room)
    assert (await waiting).json()["messages"] == []  # its wait never returned the DM
    assert [e for _, e in await tried(gh, "cloudy")] == ["listening"]
    for _ in range(30):
        gh.clock.advance(120)
        await gh.d.tick()
    assert len(gh.calls) >= 1


@pytest.mark.parametrize("restart", [False, True], ids=["HOLDS-no-restart", "restart"])
async def test_7d_a_ring_waiting_out_the_floor_survives_a_hub_restart(gh, restart):
    room = await _duet(gh)
    first = await gh.say("sender", room)
    gh.clock.advance(20)
    await seen(gh, "duet", 1)
    async with gh.hub.db.write() as c:  # it read the first one
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE agent_id='duet' AND room_id=?", (first, room)
        )
    await gh.say("sender", room)
    assert len(gh.calls) == 1 and gh.d._pending["duet"].count == 1
    if restart:
        old = gh.d
        gh.d = WakeDispatcher(
            gh.hub.db, gh.hub.app.state.notifier, http=old._http, clock=gh.clock, default_tz="UTC",
            policy=POLICY, resolver=public_dns,
        )  # fmt: skip
        gh.d._gh_token = old._gh_token
    for _ in range(30):
        gh.clock.advance(120)
        await gh.d.tick()
    assert len(gh.calls) >= 2


async def test_7e_a_ring_github_refused_once_is_tried_again(gh):
    gh.handler.status = 500
    room = await _duet(gh)
    await gh.say("sender", room)
    gh.handler.status = 201
    for _ in range(30):
        gh.clock.advance(120)
        await gh.d.tick()
    assert len(gh.calls) >= 2


async def test_7g_a_routine_ring_nobody_acted_on_is_retried_like_the_other_cloud_kinds(rig):
    from tests.delivery.test_ring_dm_now import ROUTINE

    rig.d._secret = lambda item: "tok"
    await rig.agent("bob", ROUTINE)
    await rig.say("sender", await rig.dm("sender", "bob"))
    assert len(rig.posts) == 1
    for _ in range(30):
        rig.clock.advance(120)
        await rig.d.tick()
    assert len(rig.posts) > 1


async def test_7h_the_ladder_does_not_give_a_cloud_agent_with_a_doorbell_four_hours(gh):
    from datetime import UTC, datetime

    from hub.agents import service
    from hub.delivery import ladder
    from tests.delivery.conftest import add_message

    await ladder.sweep(gh.hub.db)
    await service.create_permanent(
        gh.hub.db, "test", id="cloudy", kind="claude_app", tier="public",
        scopes=["hub:read", "hub:send"], wake=GITHUB,
    )  # fmt: skip
    room = await gh.dm("sender", "cloudy")
    await add_message(gh.hub, "sender", room=room)
    await ladder.sweep(gh.hub.db, datetime.now(UTC) + timedelta(seconds=10))
    item = await gh.hub.db.fetchone("SELECT created_at, due_at FROM ladder_items WHERE agent_id='cloudy'")
    wait = (unread._t(item["due_at"]) - unread._t(item["created_at"])).total_seconds()
    assert wait < 3600


async def test_2c_HOLDS_the_ladder_does_stop_on_displayed(rig):
    from datetime import UTC, datetime

    from hub.delivery import ladder
    from tests.delivery.conftest import add_message

    await ladder.sweep(rig.hub.db)
    await rig.agent("bob", None)
    room = await rig.dm("sender", "bob")
    m, seq = await add_message(rig.hub, "sender", room=room)
    await record_displayed(rig.hub.db, "bob", [m])
    await ladder.sweep(rig.hub.db, datetime.now(UTC) + timedelta(seconds=10))
    item = await rig.hub.db.fetchone("SELECT done_at FROM ladder_items WHERE seq=?", (seq,))
    assert item["done_at"] is not None


async def test_7f_HOLDS_dm_and_mention_to_github_agent_ring_at_once(gh):
    room = await _duet(gh)
    await seen(gh, "duet")
    await gh.say("sender", room)
    assert len(gh.calls) == 1
