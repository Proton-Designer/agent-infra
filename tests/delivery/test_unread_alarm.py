"""UNREAD-ALARM: one alert when an agent stops reading, with the likely cause; one all-clear; a daily probe."""

import pytest

from hub.console import agents as console_agents
from hub.delivery import unread
from hub.delivery.inbox import record_displayed
from hub.messages import attention, system_posts
from tests.delivery.test_wake import NTFY, rig  # noqa: F401
from tests.delivery.test_wake_github import _duet, _ops, gh  # noqa: F401

CFG = unread.Config(after_s=900, alarm="on", reach="on", reach_at="00:00")


async def sweep(rig, cfg=CFG):  # noqa: F811
    await unread.sweep(rig.hub.db, rig.hub.app.state.notifier, cfg, rig.clock())


async def reach(rig, cfg=CFG):  # noqa: F811
    await unread.reach(rig.hub.db, rig.hub.app.state.notifier, cfg, rig.clock())


async def told(rig, room=system_posts.OWNER_ROOM):  # noqa: F811
    rows = await rig.hub.db.fetchall(
        "SELECT body FROM messages WHERE room_id=? AND kind='system' ORDER BY seq", (room,)
    )
    return [r["body"] for r in rows]


async def dm(rig, to="bob", wake=None, sender="sender"):  # noqa: F811
    """A DM to `to`, stamped at the rig's clock."""
    await rig.agent(to, wake)
    room = await rig.dm(sender, to)
    seq = await rig.say(sender, room)
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET created_at=? WHERE seq=?",
            (rig.clock().strftime("%Y-%m-%dT%H:%M:%S.000Z"), seq),
        )
    return room, seq


async def read(rig, room, seq, agent="bob"):  # noqa: F811
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id=?", (seq, room, agent)
        )


async def test_one_alert_at_fifteen_minutes_and_one_all_clear(rig):  # noqa: F811
    room, seq = await dm(rig)
    rig.clock.advance(890)
    await sweep(rig)
    assert await told(rig) == []
    rig.clock.advance(20)
    await sweep(rig)
    [alert] = await told(rig)
    assert "has not read 1 message(s) for 15 min" in alert and "send-only" in alert
    rig.clock.advance(3600)
    await rig.say("sender", room)
    await sweep(rig)
    assert len(await told(rig)) == 1  # no second alert in the same outage
    await read(rig, room, 10**9)
    await sweep(rig)
    assert len(await told(rig)) == 1
    rig.clock.advance(900)  # said once it has lasted for 15 minutes
    await sweep(rig)
    await sweep(rig)
    assert [t for t in await told(rig) if "read its messages again" in t] == [(await told(rig))[1]]


async def test_room_chatter_is_nobodys_alarm(rig):  # noqa: F811
    await rig.agent("bob", None)
    await rig.set_notify("room-general", "bob", "all")
    await rig.say("sender", "room-general")
    rig.clock.advance(2000)
    await sweep(rig)
    assert await told(rig) == []


async def test_each_cause_is_said(rig):  # noqa: F811
    await rig.agent("bob", NTFY)
    row = await rig.hub.db.fetchone("SELECT id, wake, lifecycle FROM agents WHERE id='bob'")
    at = "2000-01-01T00:00:00.000Z"
    assert "no ring has gone out" in await unread.cause(rig.hub.db, row, at)

    async def ring(ok, error, when):
        async with rig.hub.db.write() as c:
            await c.execute(
                "INSERT INTO wake_log(id, agent_id, type, reason, at, ok, error) VALUES (?,?,?,?,?,?,?)",
                (when, "bob", "ntfy", "x", when, ok, error),
            )

    await ring(1, None, "2001-01-01T00:00:00.000Z")
    assert "sent and never read" in await unread.cause(rig.hub.db, row, at)
    await ring(0, "dns_error", "2002-01-01T00:00:00.000Z")
    assert "failing (dns_error)" in await unread.cause(rig.hub.db, row, at)
    bare = {"id": "bob", "wake": None}
    assert "send-only" in await unread.cause(rig.hub.db, bare, at)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE tokens SET revoked_at=? WHERE agent_id='bob'", (at,))
    assert "expired or was revoked" in await unread.cause(rig.hub.db, row, at)
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO oauth_refresh(id,hash,family,agent_id,client_id,resource,created_at,expires_at,revoked_at)"
            " VALUES ('r','h','f','bob','c','res',?,?,?)",
            (at, at, at),
        )
        await c.execute(
            "INSERT INTO audit_log(at, action, target, detail) VALUES (?,'oauth.replay','bob','{\"family\":\"f\"}')",
            (at,),
        )
    assert "disconnected" in await unread.cause(rig.hub.db, row, at)


async def test_quiet_hours_hold_it_but_not_ayman(rig):  # noqa: F811
    quiet = {**NTFY, "quiet_hours": {"start": "00:00", "end": "23:59", "tz": "UTC"}}
    await dm(rig, "bob", quiet)
    rig.clock.advance(1000)
    await sweep(rig)
    assert await told(rig) == []
    await dm(rig, "carl", quiet, sender="ayman")
    rig.clock.advance(1000)
    await sweep(rig)
    [alert] = await told(rig)
    assert "carl" in alert


@pytest.mark.parametrize(
    "by,state,again",
    [
        ("doorbell", None, True),  # class REPORT: a line in the digest, it never reached his phone
        ("ladder", "pushed", False),
        ("ladder", "queued", False),  # it rings him when his quiet hours end
        ("ladder", "held", True),  # over the day's budget: only a line in the digest
        ("ladder", "digest", True),
    ],
)
async def test_the_doorbell_or_ladder_already_told_him(rig, by, state, again):  # noqa: F811
    _, seq = await dm(rig)
    since = (await rig.hub.db.fetchone("SELECT created_at FROM messages WHERE seq=?", (seq,)))[0]
    async with rig.hub.db.write() as c:
        if by == "doorbell":
            await c.execute(
                "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('wake_rings', ?, ?)",
                ('{"lapsed": {"bob": {"at": 1}}}', "2000-01-01T00:00:00.000Z"),
            )
        else:
            await c.execute(
                "INSERT INTO attention_items(seq, cls, subject_key, created_at, ring, state)"
                " VALUES (?,'interrupt',?,?,0,?)",
                (seq, f"stuck:bob:sender:{since}", since, state),
            )
    rig.clock.advance(1000)
    await sweep(rig)
    assert len(await told(rig)) == int(again)
    assert (await unread.outages(rig.hub.db))["bob"]["alerted"] is again


async def test_off_and_shadow_alert_nobody(rig):  # noqa: F811
    await dm(rig)
    rig.clock.advance(1000)
    await sweep(rig, unread.Config(alarm="off"))
    assert await unread.outages(rig.hub.db) == {}
    await sweep(rig, unread.Config(alarm="shadow"))
    assert await told(rig) == [] and "bob" in await unread.outages(rig.hub.db)


async def test_the_card_says_not_reading(rig):  # noqa: F811
    await dm(rig)
    rig.clock.advance(1000)
    await sweep(rig)
    cards = await console_agents.agent_cards(rig.hub.db, rig.clock())
    card = console_agents._card_of(cards, "bob")
    assert card is not None
    assert any(f["label"] == "Not reading: 1 unread for 16 min" for f in card["flags"])


async def test_the_daily_probe_read_and_not_read(rig):  # noqa: F811
    await rig.agent("bob", NTFY)
    await rig.agent("carl", NTFY)
    await reach(rig)
    sent = await unread.probes(rig.hub.db)
    assert {"bob", "carl"} <= set(sent)
    await reach(rig)
    assert await unread.probes(rig.hub.db) == sent  # once a day
    await read(rig, sent["bob"]["room"], sent["bob"]["seq"])
    rig.clock.advance(1200)
    await sweep(rig)
    assert await told(rig) == []  # a probe has its own hour, not fifteen minutes
    rig.clock.advance(2500)
    await reach(rig)
    now = await unread.probes(rig.hub.db)
    assert now["bob"]["ok"] is True and now["carl"]["ok"] is False
    assert any("carl" in t for t in await told(rig))
    assert any("did not read" in t for t in await told(rig, system_posts.OPS_ROOM))


async def test_the_probe_in_shadow_records_only(rig):  # noqa: F811
    await rig.agent("bob", NTFY)
    cfg = unread.Config(reach="shadow", reach_at="00:00")
    before = await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    await reach(rig, cfg)
    rig.clock.advance(3700)
    await reach(rig, cfg)
    assert (await unread.probes(rig.hub.db))["bob"] | {"at": ""} == {
        "at": "",
        "room": None,
        "seq": None,
        "ok": None,
    }
    after = await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
    assert after["n"] == before["n"] and rig.posts == []  # nothing sent, nothing rung
    assert await told(rig) == [] and await told(rig, system_posts.OPS_ROOM) == []


async def test_after_the_unread_alarm_the_doorbell_alert_stays_silent(gh):  # noqa: F811
    gh.d.retry_schedule = ()  # the lapse path only; RING-RETRY has its own tests
    room = await _duet(gh)
    await gh.say("sender", room)
    async with gh.hub.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('unread_alarm', ?, ?)",
            ('{"duet": {"alerted": true, "n": 1, "seen": {}}}', "2000-01-01T00:00:00.000Z"),
        )
    for minutes in (21, 21):  # the reminder, then where the lapse alert would be
        gh.clock.advance(minutes * 60)
        await gh.d.tick()
    assert await _ops(gh, "doorbell_lapsed") == []
    assert "duet" in gh.d._lapsed  # still tracked as lapsed, only not said twice


async def test_a_sender_cannot_hide_a_message_by_calling_it_a_probe(rig):  # noqa: F811
    _, seq = await dm(rig)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE messages SET data=? WHERE seq=?", ('{"alert":"reach_probe"}', seq))
    rig.clock.advance(1000)
    await sweep(rig)
    assert len(await told(rig)) == 1


async def test_a_persona_is_judged_by_its_connectors_sign_in(rig):  # noqa: F811
    await rig.agent("door", None)
    await rig.agent("kid", None)
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO personas(agent_id, door_id, created_by, created_at) VALUES ('kid','door','ayman','x')"
        )
        await c.execute("DELETE FROM tokens WHERE agent_id='kid'")
    kid = {"id": "kid", "wake": None}
    assert "expired" not in await unread.cause(rig.hub.db, kid, "2000-01-01T00:00:00.000Z")
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE tokens SET revoked_at='x' WHERE agent_id='door'")
    assert "expired or was revoked" in await unread.cause(
        rig.hub.db, kid, "2000-01-01T00:00:00.000Z"
    )


async def test_an_address_another_agent_reads_is_not_judged(rig):  # noqa: F811
    await dm(rig)
    await rig.agent("reader", None)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE agents SET inbox_to='reader' WHERE id='bob'")
    rig.clock.advance(1000)
    await sweep(rig)
    assert await told(rig) == [] and "bob" not in await unread.outages(rig.hub.db)


async def test_the_nobody_reads_line_is_not_unread_mail(rig):  # noqa: F811
    _, seq = await dm(rig)
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET sender_id='system', data=? WHERE seq=?",
            ('{"alert":"unreachable"}', seq),
        )
    rig.clock.advance(1000)
    await sweep(rig)
    assert await told(rig) == []


@pytest.mark.parametrize("forwarded", [False, True])
async def test_a_forwarded_address_brings_no_doorbell_alert(gh, forwarded):  # noqa: F811
    gh.d.retry_schedule = ()
    room = await _duet(gh)
    await gh.say("sender", room)
    if forwarded:
        async with gh.hub.db.write() as c:
            await c.execute("UPDATE agents SET inbox_to='sender' WHERE id='duet'")
    for _ in range(2):
        gh.clock.advance(21 * 60)
        await gh.d.tick()
    assert len(await _ops(gh, "doorbell_lapsed")) == (0 if forwarded else 1)


async def shown(rig, seq, agent="bob"):  # noqa: F811
    """What the session's hooks report: this message appeared in its transcript (a channel push that arrived)."""
    row = await rig.hub.db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,))
    await record_displayed(rig.hub.db, agent, [row["id"]])


async def test_a_pushed_message_the_session_displayed_is_not_unread(rig):  # noqa: F811
    _, seq = await dm(rig)
    await shown(rig, seq)
    rig.clock.advance(1000)
    await sweep(rig)
    assert await told(rig) == [] and "bob" not in await unread.outages(rig.hub.db)


async def test_a_push_that_never_arrived_still_counts_and_a_later_display_clears_it(rig):  # noqa: F811
    room, first = await dm(rig)
    second = await rig.say("sender", room)
    rig.clock.advance(1000)
    await shown(rig, second)  # the later one arrived, the first did not
    await sweep(rig)
    [alert] = await told(rig)
    assert "has not read 1 message(s)" in alert
    await sweep(rig)
    assert len(await told(rig)) == 1  # no all-clear while the first is still waiting
    await shown(rig, first)
    await sweep(rig)
    rig.clock.advance(900)  # said once it has lasted for 15 minutes
    await sweep(rig)
    assert "read its messages again" in (await told(rig))[-1]


async def test_a_displayed_probe_is_reachable(rig):  # noqa: F811
    await rig.agent("bob", NTFY)
    await reach(rig)
    await shown(rig, (await unread.probes(rig.hub.db))["bob"]["seq"])
    rig.clock.advance(3700)
    await reach(rig)
    assert (await unread.probes(rig.hub.db))["bob"]["ok"] is True


# ------------------------------------------------------------------------------- RECEIVED: what it says, and what it does not miss
async def waiting(rig, room, sender="sender", **kw):  # noqa: F811
    """One more message, sent at the rig's clock, that the dispatcher does not hear of."""
    from tests.delivery.conftest import add_message
    from tests.delivery.test_received import stamp

    _, seq = await add_message(rig.hub, sender, room=room, **kw)
    await stamp(rig, seq)
    return seq


async def test_a_reply_in_its_thread_is_judged(rig):  # noqa: F811
    from tests.delivery.test_received import post

    await rig.agent("bob", None)
    await post(rig, "thread", decide=False)
    rig.clock.advance(1000)
    await sweep(rig)
    [alert] = await told(rig)
    assert "bob has not read 1 message(s)" in alert


async def test_a_copy_for_its_information_is_not(rig):  # noqa: F811
    _, seq = await dm(rig)
    async with rig.hub.db.write() as c:
        await c.execute("""UPDATE messages SET cc='["bob"]' WHERE seq=?""", (seq,))
    rig.clock.advance(1000)
    await sweep(rig)
    assert await told(rig) == []


async def test_what_waited_for_the_usage_window_is_not_called_unread(rig):  # noqa: F811
    """The hub itself kept it back; when the window resets a notice of its own names it."""
    _, seq = await dm(rig)
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO quota_holds(agent_id, seq, message_id, sender_id, release_at, created_at)"
            " SELECT 'bob', seq, id, 'sender', '2026-11-22T14:00:00.000Z', created_at FROM messages WHERE seq=?",
            (seq,),
        )
    rig.clock.advance(1000)
    await sweep(rig)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE quota_holds SET released_at='2026-11-22T14:00:00.000Z'")
    rig.clock.advance(3 * 3600)
    await sweep(rig)
    assert await told(rig) == []


async def test_his_own_message_is_said_once_more_in_an_open_outage(rig):  # noqa: F811
    room, _ = await dm(rig)
    rig.clock.advance(1000)
    await sweep(rig)
    assert len(await told(rig)) == 1
    his = await rig.dm("ayman", "bob")
    await waiting(rig, his, "ayman")
    rig.clock.advance(600)
    await sweep(rig)
    assert len(await told(rig)) == 1  # it gets its fifteen minutes too
    rig.clock.advance(400)
    await sweep(rig)
    assert "oldest from Ayman" in (await told(rig))[1] or "ayman" in (await told(rig))[1]
    for _ in range(3):
        await waiting(rig, his, "ayman")
        await waiting(rig, room)
        rig.clock.advance(3600)
        await sweep(rig)
    assert len(await told(rig)) == 2  # once per outage
    await read(rig, room, 10**9)
    await read(rig, his, 10**9)
    await sweep(rig)
    rig.clock.advance(900)  # said once it has lasted for 15 minutes
    await sweep(rig)
    assert "read its messages again" in (await told(rig))[-1] and len(await told(rig)) == 3


async def test_an_alert_that_already_named_his_message_is_not_repeated(rig):  # noqa: F811
    await dm(rig)
    rig.clock.advance(600)
    await waiting(rig, await rig.dm("ayman", "bob"), "ayman")
    rig.clock.advance(400)
    await sweep(rig)
    [alert] = await told(rig)
    assert "2 message(s)" in alert
    rig.clock.advance(1000)
    await sweep(rig)
    assert len(await told(rig)) == 1


@pytest.mark.parametrize("hours", [5, 25, 80])
async def test_silence_that_outlasts_a_long_quiet_time_is_told_when_it_ends(rig, hours):  # noqa: F811
    from hub.limits.manager import Limits

    room, seq = await dm(rig)
    await Limits.set_paused(rig.hub.db, "ayman", True)
    for _ in range(hours):
        rig.clock.advance(3600)
        await sweep(rig)
    assert await told(rig) == []
    await Limits.set_paused(rig.hub.db, "ayman", False)
    await sweep(rig)
    assert len(await told(rig)) == 1
    await read(rig, room, seq)
    await sweep(rig)
    rig.clock.advance(900)  # said once it has lasted for 15 minutes
    await sweep(rig)
    assert (
        len(await told(rig)) == 2
    )  # the all-clear: an outage as old as the hold is closed like any other
    assert await unread._get(rig.hub.db, unread.HELD_KEY) == {}


async def test_mail_read_during_a_long_quiet_time_is_no_alarm_after_it(rig):  # noqa: F811
    quiet = {**NTFY, "quiet_hours": {"start": "00:00", "end": "23:59", "tz": "UTC"}}
    room, seq = await dm(rig, "bob", quiet)
    rig.clock.advance(3600)
    await sweep(rig)
    await read(rig, room, seq)
    await sweep(rig)
    await rig.set_wake("bob", NTFY)
    await sweep(rig)
    assert await told(rig) == [] and await unread._get(rig.hub.db, unread.HELD_KEY) == {}


async def test_an_outage_does_not_end_because_the_message_expired(rig):  # noqa: F811
    _, seq = await dm(rig)
    rig.clock.advance(1000)
    await sweep(rig)
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET expires_at='2026-01-01T00:00:00.000Z' WHERE seq=?", (seq,)
        )
    await sweep(rig)
    assert not any("again" in t for t in await told(rig))
    assert "bob" in await unread.outages(rig.hub.db)


@pytest.fixture(params=[True, False], ids=["attention-on", "attention-off"])
def attention_mode(request):
    from hub.messages import attention

    attention.configure(request.param, 8, "00:00-00:00", "America/Chicago")
    yield request.param
    attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def pushes(rig, done):  # noqa: F811
    """Every new line in his messages goes to the dispatcher, as the hub's own loop does; the pushes to his phone so far."""
    for r in await rig.hub.db.fetchall(
        "SELECT seq FROM messages WHERE room_id=? ORDER BY seq", (system_posts.OWNER_ROOM,)
    ):
        if r["seq"] not in done:
            done.add(r["seq"])
            await rig.d.on_message(r["seq"])
    await rig.d.tick()
    return len([c for c in rig.calls if "ntfy" in str(c.url)])


@pytest.mark.parametrize("sender", ["ayman", "sender"])
async def test_a_lapsed_doorbell_does_not_hide_unread_mail(gh, attention_mode, sender):  # noqa: F811
    """The three deaf days, the whole way to his phone: the doorbell lapses over room chatter (a line in the digest), then a DM."""
    gh.d.retry_schedule = ()
    await _duet(gh)
    await gh.set_wake("ayman", NTFY)
    await gh.set_notify("room-general", "duet", "all")
    await gh.say("sender", "room-general")
    for _ in range(3):
        gh.clock.advance(21 * 60)
        await gh.d.tick()
    assert len(await _ops(gh, "doorbell_lapsed")) == 1
    done: set[int] = set()
    before = await pushes(gh, done)
    gh.clock.advance(3700)
    await waiting(gh, await gh.dm(sender, "duet"), sender)
    for _ in range(12):
        gh.clock.advance(3600)
        await unread.sweep(gh.hub.db, None, CFG, gh.clock())
        total = await pushes(gh, done)
    assert total - before == 1


async def test_an_alert_whose_push_failed_reaches_him_later(gh, attention_mode):  # noqa: F811
    await gh.set_wake("ayman", NTFY)
    gh.handler.status = 503
    await dm(gh)
    gh.clock.advance(1000)
    await unread.sweep(gh.hub.db, None, CFG, gh.clock())
    done: set[int] = set()
    assert await pushes(gh, done) == 1
    gh.handler.status = 200
    for _ in range(10):
        gh.clock.advance(60)
        await unread.sweep(gh.hub.db, None, CFG, gh.clock())
        total = await pushes(gh, done)
    assert total == 2


async def forget_that_he_was_told_of_his(rig):  # noqa: F811
    """The row as the hub before this version wrote it: no word on whether his own message was among what he was told."""
    open_ = await unread.outages(rig.hub.db)
    for o in open_.values():
        o.pop("owner", None)
    await unread._put(rig.hub.db, unread.STATE_KEY, open_)


@pytest.mark.parametrize("his_first", [True, False])
async def test_the_first_start_of_this_version_repeats_nothing_he_was_told(rig, his_first):  # noqa: F811
    room, _ = await dm(rig, sender="ayman" if his_first else "sender")
    rig.clock.advance(1000)
    await sweep(rig)
    assert len(await told(rig)) == 1
    if not his_first:  # his message joined later, and no alert has named it: that is news
        await waiting(rig, await rig.dm("ayman", "bob"), "ayman")
    await forget_that_he_was_told_of_his(rig)
    rig.clock.advance(15 * 3600)
    await sweep(rig)
    await sweep(rig)
    assert len(await told(rig)) == (1 if his_first else 2)


@pytest.mark.parametrize("hours,rings_at_night", [(0.3, True), (15, False)])
async def test_only_a_message_he_wrote_lately_rings_him_at_night(rig, hours, rings_at_night):  # noqa: F811
    attention.configure(True, 8, "00:00-23:59", "UTC")
    try:
        await dm(rig, sender="ayman")
        rig.clock.advance(hours * 3600)  # the hub was off, or an older one had not told him
        await sweep(rig)
        [item] = await rig.hub.db.fetchall("SELECT seq FROM attention_items")
        assert await attention.judge(rig.hub.db, item["seq"], rig.clock()) is rings_at_night
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")


@pytest.mark.parametrize("reads", [False, True])
@pytest.mark.parametrize("joined", [False, True])
async def test_a_machines_supervisor_that_reads_nothing_is_never_an_outage(rig, reads, joined):  # noqa: F811
    """Also not one that an older hub opened and never told him of: at the first start it was a push about a program."""
    room, seq = await dm(rig)
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET scopes='[\"hub:read\",\"hub:provision\"]', created_at='2020-01-01T00:00:00.000Z' WHERE id='bob'"
        )
        if joined:  # on a used hub: the cursor of a room it was put in stands at the newest message there was then (rooms.invite)
            await c.execute("INSERT INTO rooms(id, kind, name, created_at) VALUES ('r9','channel','#r9','2026-01-01')")  # fmt: skip
            await c.execute(
                "INSERT INTO members(room_id, agent_id, joined_at, last_read_seq)"
                " SELECT 'r9', 'bob', strftime('%Y-%m-%dT%H:%M:%fZ', MAX(created_at)), MAX(seq) FROM messages"
            )
        if reads:  # the scope alone says nothing: this one is an agent that has read before
            await c.execute("UPDATE members SET last_read_seq=1 WHERE agent_id='bob' AND room_id!=?", (room,))  # fmt: skip
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES ('x','x','x') ON CONFLICT(key) DO NOTHING"
            )
    await unread._put(
        rig.hub.db,
        unread.STATE_KEY,
        {
            "bob": {
                "since": rig.clock().strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "n": 1,
                "seen": {room: seq},
                "alerted": False,
            }
        },  # fmt: skip
    )
    rig.clock.advance(1200)
    await sweep(rig)
    assert len(await told(rig)) == int(reads)
    assert ("bob" in await unread.outages(rig.hub.db)) is reads
