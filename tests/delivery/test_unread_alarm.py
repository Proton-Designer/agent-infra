"""UNREAD-ALARM: one alert when an agent stops reading, with the likely cause; one all-clear; a daily probe."""

import pytest

from hub.console import agents as console_agents
from hub.delivery import unread
from hub.delivery.inbox import record_displayed
from hub.messages import system_posts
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


async def test_the_doorbell_or_ladder_already_told_him(rig):  # noqa: F811
    await dm(rig)
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('wake_rings', ?, ?)",
            ('{"lapsed": {"bob": {"at": 1}}}', "2000-01-01T00:00:00.000Z"),
        )
    rig.clock.advance(1000)
    await sweep(rig)
    assert await told(rig) == [] and (await unread.outages(rig.hub.db))["bob"]["alerted"] is False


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
    assert "read its messages again" in (await told(rig))[-1]


async def test_a_displayed_probe_is_reachable(rig):  # noqa: F811
    await rig.agent("bob", NTFY)
    await reach(rig)
    await shown(rig, (await unread.probes(rig.hub.db))["bob"]["seq"])
    rig.clock.advance(3700)
    await reach(rig)
    assert (await unread.probes(rig.hub.db))["bob"]["ok"] is True
