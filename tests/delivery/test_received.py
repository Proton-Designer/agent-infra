"""RECEIVED: one answer to "has it got this message", whoever asks (hub/delivery/received.py)."""
# ruff: noqa: F811  (pytest fixtures imported from the sibling wake test modules)

import json
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub.delivery import briefing, ladder, queue, receipts, unread
from hub.delivery.inbox import fetch_inbox, peek_counts, record_displayed
from hub.mcp.tools import _read
from hub.messages import roles
from tests.delivery.conftest import add_message
from tests.delivery.test_ring_dm_now import TMUX
from tests.delivery.test_unread_alarm import sweep, told
from tests.delivery.test_wake import rig, seen  # noqa: F401
from tests.delivery.test_wake_github import WAKE as GITHUB
from tests.delivery.test_wake_github import gh  # noqa: F401

HUB = Path(__file__).resolve().parents[2] / "hub"
ME = "bob"


async def stamp(rig, seq):
    """The message was sent at the rig's clock, not the wall's."""
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET created_at=? WHERE seq=?",
            (rig.clock().strftime("%Y-%m-%dT%H:%M:%S.000Z"), seq),
        )


async def mid(rig, seq):
    return (await rig.hub.db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,)))["id"]


async def post(rig, how, sender="sender", to=ME, *, decide=True):
    """One message addressed to `to`: a DM, an @mention, or a reply in a thread it started. Returns (room, seq)."""
    room = await rig.dm(sender, to) if how == "dm" else "room-general"
    root = None
    if how == "thread":
        _, first = await add_message(rig.hub, to, room=room)
        root = await mid(rig, first)
    _, seq = await add_message(
        rig.hub, sender, room=room, mentions=[to] if how == "mention" else None
    )
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE messages SET thread_root=? WHERE seq=?", (root, seq))
    await stamp(rig, seq)
    if decide:
        await rig.d.on_message(seq)
    return room, seq


async def scoped_wait(rig, agent=ME):
    """wait_for_message without `room`, as it runs live (HUB_COMMS_V2_SCOPED_WAIT)."""
    state = SimpleNamespace(db=rig.hub.db)
    who = SimpleNamespace(agent_id=agent, tier="local")
    return await _read(state, who, 20, None, False, True, scoped=True)  # type: ignore[arg-type]


async def receive(rig, way, room, seq):
    db, m = rig.hub.db, await mid(rig, seq)
    if way == "wait_for_message":
        assert seq in [e["seq"] for e in (await scoped_wait(rig))["messages"]]
    elif way == "displayed":
        await record_displayed(db, ME, [m])
    elif way == "working_on":
        await receipts.working_on(db, ME, m)
    elif way == "answer":
        root = (await db.fetchone("SELECT thread_root FROM messages WHERE seq=?", (seq,)))[0]
        _, mine = await add_message(rig.hub, ME, room=room)
        if not room.startswith("dm:"):
            async with db.write() as c:
                await c.execute("UPDATE messages SET thread_root=? WHERE seq=?", (root or m, mine))
    else:
        sql, args = {
            "read_inbox": (
                "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id=?",
                (seq, room, ME),
            ),
            "ack": ("INSERT INTO acks(message_id, agent_id, at) VALUES (?,?,'t')", (m, ME)),
            "reaction": (
                "INSERT INTO message_reactions(message_id, agent_id, emoji, created_at) VALUES (?,?,'ok','t')",
                (m, ME),
            ),
        }[way]
        async with db.write() as c:
            await c.execute(sql, args)


async def heartbeat(rig, agent=ME):
    await seen(rig, agent, 0)


WAYS = [
    "read_inbox",
    "wait_for_message",
    "displayed",
    "ack",
    "working_on",
    "reaction",
    "answer",
]
HOW = ["dm", "mention", "thread"]


async def everyone(rig, seq):
    """What each part of the hub believes: True = still waiting for it."""
    db = rig.hub.db
    async with db.write() as c:  # an item as the ladder opened it when the message was sent
        await c.execute(
            "INSERT INTO ladder_items(seq, agent_id, sender_id, created_at, rung, fired, due_at)"
            " VALUES (?,?,'sender','t',1,'','9999')",
            (seq, ME),
        )
    await ladder.sweep(db)
    item = await db.fetchone("SELECT done_at FROM ladder_items WHERE seq=?", (seq,))
    return {
        "unread alarm": bool(await unread._unread(db, ME, "")),
        "ladder": item["done_at"] is None,
        "queue position": await queue.position(db, ME, seq + 1) > 0,
        "load of a role holder": await roles._unread(db, ME) > 0,
    }


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("way", [*WAYS, None])
async def test_every_part_of_the_hub_gives_the_same_answer(rig, how, way):
    await rig.agent(ME, None)
    room, seq = await post(rig, how)
    if way:
        await receive(rig, way, room, seq)
    else:
        await heartbeat(rig)  # it lives: that says nothing about its mail
    got = await everyone(rig, seq)
    assert set(got.values()) == {way is None}, got


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("way", [*WAYS, None])
async def test_a_ring_that_waited_goes_only_for_what_it_has_not_received(rig, how, way):
    node = rig.hub.app.state.notifier.subscribe("node-mini")
    await rig.agent(ME, TMUX, machine="mini")
    await seen(rig, ME)  # a terminal that was there a moment ago: held for 75 s
    room, seq = await post(rig, how)
    assert [r["error"] for r in await rig.log(ME)] == ["recently_seen"]
    if way:
        await receive(rig, way, room, seq)
    rig.clock.advance(80)
    if not way:
        await heartbeat(rig)
    await rig.d.tick()
    assert node.queue.qsize() == int(way is None)


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("way", [*WAYS, None])
async def test_the_end_of_a_quiet_time_rings_only_for_what_it_has_not_received(rig, how, way):
    await rig.agent(ME)
    room, seq = await post(rig, how, decide=False)
    if way:
        await receive(rig, way, room, seq)
    assert await rig.d.wake_unread(ME) is (way is None)
    assert len(rig.posts) == int(way is None)


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("way", [*WAYS, "heartbeat", None])
async def test_a_doorbell_is_rung_again_until_the_mail_is_received(gh, how, way):
    """A call under its name proves that it lives. Its mail is still unread, so the ring is still repeated."""
    await gh.agent(ME, GITHUB, tier="public")
    room, seq = await post(gh, how)
    assert len(gh.calls) == 1
    gh.clock.advance(60)
    if way == "heartbeat":
        await heartbeat(gh)
    elif way:
        await receive(gh, way, room, seq)
    await gh.d.tick()
    gh.clock.advance(300)
    await gh.d.tick()
    assert len(gh.calls) == (2 if way in ("heartbeat", None) else 1)


async def test_a_sign_of_life_stops_the_lapse_alert_and_not_the_question_whether_it_read(gh):
    from tests.delivery.test_wake_github import _ops

    await gh.agent(ME, GITHUB, tier="public")
    await post(gh, "dm")
    for _ in range(10):  # 100 minutes: it calls the hub after every ring and never reads
        gh.clock.advance(600)
        await heartbeat(gh)
        await gh.d.tick()
        gh.clock.advance(1)
        await gh.d.tick()
    texts = [json.loads(c.content)["body"] for c in gh.calls]
    assert len(texts) == 4 and not any("reminder" in t for t in texts)  # the ring and its 3 retries
    assert await _ops(gh, "doorbell_lapsed") == []
    await sweep(gh)
    assert len([t for t in await told(gh) if "has not read" in t]) == 1  # the alarm asks that


async def test_silence_after_a_sign_of_life_is_a_lapse_after_all(gh):
    from tests.delivery.test_wake_github import _ops

    gh.d.retry_schedule = ()
    await gh.agent(ME, GITHUB, tier="public")
    await gh.set_notify("room-general", ME, "all")
    await gh.say("sender", "room-general")
    gh.clock.advance(60)
    await heartbeat(gh)
    await gh.d.tick()
    gh.clock.advance(3600)
    await gh.say("sender", "room-general")  # a newer ring, and nothing since
    for _ in range(2):
        gh.clock.advance(21 * 60)
        await gh.d.tick()
    assert len(await _ops(gh, "doorbell_lapsed")) == 1


async def test_one_unread_among_displayed_ones_is_still_rung(rig):
    """The newest was shown, an older one never arrived: judged message by message, not by the newest."""
    node = rig.hub.app.state.notifier.subscribe("node-mini")
    await rig.agent(ME, TMUX, machine="mini")
    await seen(rig, ME)
    await post(rig, "dm")
    _, second = await post(rig, "dm")
    await record_displayed(rig.hub.db, ME, [await mid(rig, second)])
    rig.clock.advance(80)
    await rig.d.tick()
    assert node.queue.qsize() == 1


async def test_a_post_elsewhere_in_a_busy_room_is_no_answer(rig):
    await rig.agent(ME, None)
    room, _ = await post(rig, "mention")
    await add_message(rig.hub, ME, room=room)
    assert await unread._unread(rig.hub.db, ME, "")


async def test_a_wait_does_not_receive_the_room_chatter_it_passed(rig):
    """A wait without `room` returns only what is addressed to the agent: older posts in a room it follows stay unread."""
    await rig.agent(ME)
    await rig.set_notify("room-general", ME, "all")
    _, chatter = await add_message(rig.hub, "sender", room="room-general")
    await post(rig, "mention", decide=False)
    await scoped_wait(rig)
    assert await rig.d.wake_unread(ME)
    assert rig.d._rings == {} and len(rig.posts) == 1
    left = await fetch_inbox(
        rig.hub.db, ME, since=None, room=None, mentions_only=False, limit=100
    )  # fmt: skip
    assert chatter in [m["seq"] for m in left]


# ------------------------------------------------------------------------------- shown is not read, in the inbox
async def ring_reads(rig, since):
    got = await fetch_inbox(
        rig.hub.db, ME, since=since, room=None, mentions_only=True, limit=100
    )  # fmt: skip
    return [m["seq"] for m in got]


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("way", ["read_inbox", "wait_for_message", "displayed", None])
async def test_a_doorbells_own_cursor_never_brings_back_what_was_read(rig, how, way):
    """The false "1 for you": the plugin's doorbell asks with the cursor it saved at its last ring."""
    await rig.agent(ME, None)
    room, seq = await post(rig, how)
    if way:
        await receive(rig, way, room, seq)
    unread_still = way in ("displayed", None)  # a new session has to learn of what another one saw
    assert await ring_reads(rig, seq - 1) == ([seq] if unread_still else [])
    assert (await peek_counts(rig.hub.db, ME))["for_me"] == int(unread_still)
    summary = (await briefing.build(rig.hub.db, ME))["summary"]
    assert summary.startswith("Nothing") is not unread_still
    everything = await fetch_inbox(
        rig.hub.db, ME, since=seq - 1, room=None, mentions_only=False, limit=100
    )  # fmt: skip
    assert seq in [m["seq"] for m in everything]  # a plain read by cursor is a page of the log


@pytest.mark.guard
def test_no_other_module_decides_by_a_cursor_of_its_own():
    """`last_read_seq` as a bound for the rows to look at (m.seq > ...) is fine next to received_sql / read_sql. A module that
    uses it alone is a new meaning of "received"."""
    own = {
        "delivery/received.py",
        "delivery/channel_state.py",
        "delivery/reaper.py",  # keeps the cursor of a deleted agent
        "delivery/digest.py",  # Ayman's own digest: how much waits, per room
        "delivery/librarian_gate.py",
    }
    bad = []
    for path in [
        *(HUB / "delivery").glob("*.py"),
        HUB / "messages/roles.py",
        HUB / "bridges/doorbell.py",
    ]:
        name, src = path.relative_to(HUB).as_posix(), path.read_text()
        if name not in own and re.search(r"seq > \w+\.last_read_seq", src):
            if "received_sql(" not in src and "read_sql(" not in src:
                bad.append(name)
        if name not in own and "displayed:" in src and name != "delivery/inbox.py":
            bad.append(name)
    assert bad == []


async def test_the_ladder_sweep_writes_nothing_while_nothing_changes(rig):
    """It runs every two seconds, and every read of the hub waits for an open write."""
    db = rig.hub.db
    await rig.agent(ME, None)
    await ladder.sweep(db)
    await post(rig, "dm")
    await ladder.sweep(db)
    opened = []
    write = db.write

    def counted():
        opened.append(1)
        return write()

    db.write = counted
    await ladder.sweep(db)
    assert opened == []


async def test_the_ladder_looks_receipts_up_by_index(rig):
    """Without the room it read every receipt there is, once per open item, inside a write (2 s on a hub of a few weeks)."""
    plan = await rig.hub.db.fetchall(
        f"EXPLAIN QUERY PLAN SELECT 1 FROM ladder_items WHERE done_at IS NULL AND {ladder._PUSHED}",
        ("t",),
    )
    steps = [p["detail"] for p in plan if re.search(r"\be\b", p["detail"])]
    assert steps and all(s.startswith("SEARCH e ") for s in steps), steps


async def test_a_mention_read_with_a_wait_never_climbs_to_ayman(rig):
    """The ladder's last rung is a push to him: "has not read"."""
    db = rig.hub.db
    await rig.agent(ME, None)
    await ladder.sweep(db)
    _, seq = await post(rig, "mention")
    await scoped_wait(rig)
    from datetime import UTC, datetime

    at = datetime.now(UTC)
    for n in range(1, 40):
        await ladder.sweep(db, at + timedelta(minutes=n))
    assert await ladder.stuck(db, at + timedelta(hours=1)) == []
