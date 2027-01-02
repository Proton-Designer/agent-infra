"""UNREAD-ALARM, what it must not lose or repeat: an outage stored while nobody was told, a session that was shown a message and then
died, an outage that stands for days, and an error in the middle of a sweep."""
# ruff: noqa: F811  (pytest fixtures imported from the sibling wake test modules)

from datetime import UTC, datetime, timedelta

import pytest

from hub.db.util import now as wall
from hub.delivery import digest, unread
from hub.delivery.inbox import record_displayed
from hub.limits.manager import Limits
from hub.messages import attention
from tests.delivery.test_received import mid, post
from tests.delivery.test_unread_alarm import CFG, dm, reach, read, sweep, told, waiting
from tests.delivery.test_wake import NTFY, rig  # noqa: F401

SHADOW = unread.Config(alarm="shadow", after_s=900)
HOUR = 3600


# ------------------------------------------------------------------------------- stored silent, told when the reason is gone
@pytest.mark.parametrize("hours", [0, 5, 30, 80])
async def test_an_outage_found_in_shadow_is_told_once_after_the_alarm_is_switched_on(rig, hours):
    room, seq = await dm(rig)
    rig.clock.advance(1000)
    await sweep(rig, SHADOW)
    for _ in range(hours):
        rig.clock.advance(HOUR)
        await sweep(rig, SHADOW)
    assert await told(rig) == []
    for _ in range(4):
        await sweep(rig)
        rig.clock.advance(HOUR)
    [alert] = await told(rig)
    assert "bob has not read 1 message(s)" in alert
    await read(rig, room, seq)
    await sweep(rig)
    rig.clock.advance(900)  # said once it has lasted for 15 minutes
    await sweep(rig)
    assert "read its messages again" in (await told(rig))[-1] and len(await told(rig)) == 2


async def test_so_is_one_whose_message_expired_meanwhile(rig):
    _, seq = await dm(rig)
    rig.clock.advance(1000)
    await sweep(rig, SHADOW)
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET expires_at='2026-01-01T00:00:00.000Z' WHERE seq=?", (seq,)
        )
    for _ in range(2):
        await sweep(rig)
    assert len(await told(rig)) == 1


async def test_a_stored_outage_waits_for_the_end_of_a_pause_and_ayman_does_not(rig):
    await dm(rig)
    rig.clock.advance(1000)
    await sweep(rig, SHADOW)
    await Limits.set_paused(rig.hub.db, "ayman", True)
    await sweep(rig)
    assert await told(rig) == []
    await waiting(rig, await rig.dm("ayman", "bob"), "ayman")
    rig.clock.advance(1000)
    await sweep(rig)
    await sweep(rig)
    assert len(await told(rig)) == 1  # with his own message in it: said at once, and once
    await Limits.set_paused(rig.hub.db, "ayman", False)
    await sweep(rig)
    assert len(await told(rig)) == 1


async def test_an_outage_another_alert_stood_for_is_told_when_that_one_never_reached_him(rig):
    _, seq = await dm(rig)
    since = (await rig.hub.db.fetchone("SELECT created_at FROM messages WHERE seq=?", (seq,)))[0]

    async def ladder(state):
        async with rig.hub.db.write() as c:
            await c.execute(
                "INSERT OR REPLACE INTO attention_items(seq, cls, subject_key, created_at, ring, state)"
                " VALUES (?,'interrupt',?,?,0,?)",
                (seq, f"stuck:bob:sender:{since}", since, state),
            )

    await ladder("queued")
    rig.clock.advance(1000)
    await sweep(rig)
    await sweep(rig)
    assert await told(rig) == []
    await ladder("held")  # his quiet hours ended with the day's budget used up
    await sweep(rig)
    await sweep(rig)
    assert len(await told(rig)) == 1


async def test_a_database_error_after_an_alert_does_not_say_it_again(rig, monkeypatch):
    await dm(rig, "bob")
    await dm(rig, "carl")
    rig.clock.advance(1000)
    real, calls = unread._unread, []

    async def stalls(db, agent_id, *a, **kw):
        if agent_id == "carl" and len(calls) < 3:
            calls.append(1)
            raise RuntimeError("a read waited 5 s")
        return await real(db, agent_id, *a, **kw)

    monkeypatch.setattr(unread, "_unread", stalls)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await sweep(rig)
    await sweep(rig)
    assert sorted(t.split()[0] for t in await told(rig)) == ["bob", "carl"]


# ------------------------------------------------------------------------------- a day later: the digest
async def test_an_outage_older_than_a_day_is_one_line_in_the_digest_and_no_second_push(rig):
    room, seq = await dm(rig, "bob")
    await dm(rig, "carl")
    rig.clock.advance(1000)
    await sweep(rig)
    assert await unread.digest_line(rig.hub.db, rig.clock()) == ""
    for _ in range(50):
        rig.clock.advance(HOUR)
        await sweep(rig)
    assert len(await told(rig)) == 2  # one each, two days ago
    text = (await digest.build(rig.hub.db, at=rig.clock()))["text"]
    [line] = [x for x in text.splitlines() if "Still not reading" in x]
    assert line == "Still not reading: bob (1 unread, 2 days), carl (1 unread, 2 days)."
    await read(rig, room, seq)
    await sweep(rig)
    assert "bob" not in await unread.digest_line(rig.hub.db, rig.clock())


async def test_an_unanswered_probe_is_in_the_digest_too(rig):
    await rig.agent("bob", NTFY)
    await reach(rig)
    rig.clock.advance(3700)
    await reach(rig)
    rig.clock.advance(25 * HOUR)
    await sweep(rig)
    assert "bob (1 unread" in await unread.digest_line(rig.hub.db, rig.clock())


# ------------------------------------------------------------------------------- shown, and then nothing
class Session:
    """A Claude Code session of `bob`, on the wall clock: what its hooks and its host leave in the hub."""

    def __init__(self, rig):
        self.rig, self.at = rig, datetime.now(UTC)

    async def sql(self, text, *args):
        async with self.rig.hub.db.write() as c:
            await c.execute(text, args)

    async def shown(self, seq):
        await record_displayed(self.rig.hub.db, "bob", [await mid(self.rig, seq)])
        await self.sql("UPDATE presence SET heartbeat_at=? WHERE agent_id='bob'", wall())
        await self.sql("UPDATE tokens SET last_used_at=? WHERE agent_id='bob'", wall())

    async def sweeps(self, minutes, cfg=CFG, step=10):
        for m in range(0, minutes + 1, step):
            await unread.sweep(self.rig.hub.db, None, cfg, self.at + timedelta(minutes=m))

    def iso(self, minutes):
        return unread._iso(self.at + timedelta(minutes=minutes))


async def session(rig, how="dm", sender="sender", wake=None):
    from tests.delivery.conftest import add_message

    await rig.agent("bob", wake, machine="macbook")
    if how == "dm":
        _, seq = await add_message(rig.hub, sender, room=await rig.dm(sender, "bob"))
    elif how == "thread":
        _, seq = await post(rig, "thread", decide=False)
        await wall_time(rig, seq)
    else:
        _, seq = await add_message(
            rig.hub, sender, room="room-general", mentions=["bob"] if how == "mention" else None
        )
    s = Session(rig)
    await s.shown(seq)
    return s, seq


async def wall_time(rig, seq):
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE messages SET created_at=? WHERE seq=?", (wall(), seq))


@pytest.mark.parametrize("how,n", [("dm", 1), ("mention", 1), ("thread", 0), ("chatter", 0)])
async def test_a_session_that_was_shown_a_message_and_died_is_told_once(rig, how, n):
    s, _ = await session(rig, how)
    await s.sweeps(50)
    assert await told(rig) == []
    await s.sweeps(20 * 60, step=15)
    texts = await told(rig)
    assert len(texts) == n
    if n:
        assert "bob was shown 1 message(s) (oldest from sender) and has given no sign" in texts[0]
    assert "bob" not in await unread.outages(rig.hub.db)


async def test_in_shadow_it_is_only_noted(rig):
    s, _ = await session(rig)
    await s.sweeps(120, SHADOW)
    assert await told(rig) == [] and "bob" in await unread._get(rig.hub.db, unread.SILENT_KEY)


LIFE = {
    "a heartbeat": "UPDATE presence SET heartbeat_at=:later WHERE agent_id='bob'",
    "a call": "UPDATE tokens SET last_used_at=:later WHERE agent_id='bob'",
    "a live stream": "UPDATE presence SET connected=1 WHERE agent_id='bob'",
    "a tool hook": "INSERT INTO agent_beacons(agent_id, state, at, since) VALUES ('bob','working',:later,:later)",
    "it ended its turn": "INSERT INTO agent_turns(agent_id, started_at, ended_at) VALUES ('bob',:now,:now)",
    "it went idle": "INSERT INTO agent_beacons(agent_id, state, at, since) VALUES ('bob','idle',:now,:now)",
    "it waits at a prompt": "INSERT INTO agent_beacons(agent_id, state, at, since) VALUES ('bob','blocked_permission',:now,:now)",
    "it was closed": "UPDATE presence SET status='away' WHERE agent_id='bob'",
    "its host sees it run": "INSERT INTO team_member_state(team_id, agent_id, state, reported_at) VALUES ('t','bob','busy',:later)",
    "its usage window is full": "INSERT INTO agent_usage(agent_id, five_hour_pct, five_hour_resets_at, captured_at) VALUES ('bob',99,:far,:now)",
    "its laptop sleeps": "INSERT INTO machines(host, last_report_at, metrics) VALUES ('macbook',:now,'{}')",
    "it acknowledged": "INSERT INTO acks(message_id, agent_id, at) SELECT id,'bob',:now FROM messages WHERE seq=:seq",
    "it read it": "UPDATE members SET last_read_seq=:seq WHERE agent_id='bob'",
    "it is paused": "INSERT INTO hub_state(key, value, updated_at) VALUES ('paused','1',:now) ON CONFLICT(key) DO UPDATE SET value='1'",
}


@pytest.mark.parametrize("sign", LIFE)
async def test_it_is_not_said_of_a_session_that(rig, sign):
    s, seq = await session(rig)
    async with rig.hub.db.write() as c:
        args = {"later": s.iso(5), "now": s.iso(0), "far": s.iso(300), "seq": seq}
        await c.execute(LIFE[sign], {k: v for k, v in args.items() if f":{k}" in LIFE[sign]})
    await s.sweeps(240, step=15)
    assert await told(rig) == []


async def test_a_laptop_that_wakes_up_gets_a_moment_before_its_sessions_are_called_dead(rig):
    s, _ = await session(rig)
    await s.sql("INSERT INTO machines(host, last_report_at, metrics) VALUES ('macbook',?,'{}')", s.iso(0))  # fmt: skip
    await s.sweeps(180, step=30)
    await s.sql("UPDATE machines SET last_report_at=?", s.iso(181))
    await unread.sweep(rig.hub.db, None, CFG, s.at + timedelta(minutes=181))
    assert await told(rig) == []
    await s.sql("UPDATE presence SET heartbeat_at=? WHERE agent_id='bob'", s.iso(182))
    await unread.sweep(rig.hub.db, None, CFG, s.at + timedelta(minutes=190))
    assert await told(rig) == []


async def test_a_machine_that_only_lost_its_supervisor_does_not_hide_a_dead_session(rig):
    """Somebody else there is alive: the machine is awake (hub.machines.service.away, the one rule for it)."""
    s, _ = await session(rig)
    await s.sql("INSERT INTO machines(host, last_report_at, metrics) VALUES ('macbook',?,'{}')", s.iso(0))  # fmt: skip
    await rig.agent("neighbour", machine="macbook")
    await s.sql("INSERT INTO presence(agent_id, status, connected) VALUES ('neighbour','busy',1) ON CONFLICT(agent_id) DO UPDATE SET status='busy', connected=1")  # fmt: skip
    await s.sweeps(120)
    assert len(await told(rig)) == 1


@pytest.mark.parametrize("why", ["its laptop slept", "a pause", "it lived for a moment"])
async def test_it_is_not_said_again_after(rig, why):
    s, _ = await session(rig)
    await s.sql("INSERT INTO machines(host, last_report_at, metrics) VALUES ('macbook','9999-12-31T00:00:00.000Z','{}')")  # fmt: skip
    await s.sweeps(120)
    assert len(await told(rig)) == 1
    if why == "a pause":
        await Limits.set_paused(rig.hub.db, "ayman", True)
    elif why == "its laptop slept":
        await s.sql("UPDATE machines SET last_report_at=?", s.iso(120))
    else:
        await s.sql("UPDATE presence SET heartbeat_at=? WHERE agent_id='bob'", s.iso(125))
    for m in (130, 140, 200):
        await unread.sweep(rig.hub.db, None, CFG, s.at + timedelta(minutes=m))
    await Limits.set_paused(rig.hub.db, "ayman", False)
    await s.sql("UPDATE machines SET last_report_at='9999-12-31T00:00:00.000Z'")
    await s.sql("UPDATE presence SET heartbeat_at=NULL WHERE agent_id='bob'")
    for m in range(210, 900, 30):
        await unread.sweep(rig.hub.db, None, CFG, s.at + timedelta(minutes=m))
    assert len(await told(rig)) == 1


async def test_a_session_that_is_back_and_dies_again_is_said_again(rig):
    s, _ = await session(rig)
    await s.sweeps(120)
    assert len(await told(rig)) == 1
    from tests.delivery.conftest import add_message

    _, second = await add_message(rig.hub, "sender", room=await rig.dm("sender", "bob"))
    async with (
        rig.hub.db.write() as c
    ):  # restarted three hours later, shown the next one, dead again
        await c.execute("UPDATE messages SET created_at=? WHERE seq=?", (s.iso(180), second))
    await record_displayed(rig.hub.db, "bob", [await mid(rig, second)])
    for sql in (
        "UPDATE hub_state SET updated_at=? WHERE key='displayed:bob'",
        "UPDATE presence SET heartbeat_at=? WHERE agent_id='bob'",
        "UPDATE tokens SET last_used_at=? WHERE agent_id='bob'",
    ):
        await s.sql(sql, s.iso(181))
    for m in range(185, 400, 10):
        await unread.sweep(rig.hub.db, None, CFG, s.at + timedelta(minutes=m))
    assert len(await told(rig)) == 2


async def test_new_mail_for_a_session_already_called_dead_is_no_second_alert_unless_it_is_aymans(
    rig,
):
    from tests.delivery.conftest import add_message

    s, _ = await session(rig)
    await s.sweeps(90)
    assert len(await told(rig)) == 1
    for sender, total in (("sender", 1), ("ayman", 2)):
        _, seq = await add_message(rig.hub, sender, room=await rig.dm(sender, "bob"))
        async with rig.hub.db.write() as c:
            await c.execute("UPDATE messages SET created_at=? WHERE seq=?", (s.iso(100), seq))
        for m in (120, 150, 200):
            await unread.sweep(rig.hub.db, None, CFG, s.at + timedelta(minutes=m))
        assert len(await told(rig)) == total


async def test_it_does_not_ring_him_at_night(rig):
    """It waits for the end of his quiet hours, whoever wrote the message."""
    attention.configure(True, 8, "00:00-23:59", "UTC")
    try:
        s, _ = await session(rig, sender="ayman")
        await s.sweeps(120)
        row = await rig.hub.db.fetchone(
            "SELECT seq, source FROM attention_items WHERE subject_key LIKE 'silent:bob:%'"
        )
        assert row is not None and row["source"] is None
        assert await attention.judge(rig.hub.db, row["seq"], rig.clock()) is False
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")
