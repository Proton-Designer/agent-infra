# ruff: noqa: F811
"""TASK-234: the wake ladder over a fake clock. Each rung once and in order, only for what is for the reader, over on read or reply;
the doorbell only on evidence of an idle team member (the lead included); nothing on any wake carries message content."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from hub.console import home
from hub.delivery import digest, hook_presence, ladder, receipts
from hub.messages import stats
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.teams.conftest import make_team

LEAD, E1, E2 = "kg2-lead-1", "kg2-engineer-1", "kg2-engineer-2"
SECRET = "SECRET-BODY-WORDS"
RUNGS = (31, 31 + 121, 31 + 121 + 301, 31 + 121 + 301 + 601)  # seconds after the send


async def dm(hub, a: str, b: str) -> str:
    lo, hi = sorted((a, b))
    room = f"dm:{lo}:{hi}"
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO rooms(id, kind, created_at) VALUES (?, 'dm', '2026-01-01')",
            (room,),
        )
        for x in (a, b):
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, joined_at) VALUES (?,?,'2026-01-01')",
                (room, x),
            )
    return room


async def ready(hub):
    await make_team(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
        for a in (LEAD, E1, E2):
            await c.execute(
                "INSERT INTO team_member_state(team_id, agent_id, state, reported_at) VALUES ('kg2',?,'idle','x')",
                (a,),
            )
    await ladder.sweep(hub.db)  # the cursor starts here
    return datetime.now(UTC)


async def climb(hub, base, seconds=RUNGS):
    got = []
    for s in seconds:
        for again in (0, 1):  # a second pass at the same moment takes nothing more
            got.append(await ladder.sweep(hub.db, base + timedelta(seconds=s + again)))
    return got


async def items(hub):
    return {
        (r["agent_id"], r["seq"]): dict(r)
        for r in await hub.db.fetchall("SELECT * FROM ladder_items")
    }


async def test_each_rung_fires_once_in_order_and_ends_in_ayman_s_card(hub):
    base = await ready(hub)
    room = await dm(hub, LEAD, E1)
    _, seq = await add_message(hub, LEAD, room=room, body=SECRET)
    assert await ladder.sweep(hub.db, base + timedelta(seconds=5)) == []
    taken = [x for step in await climb(hub, base) for x in step]
    assert taken == [(seq, E1, 2), (seq, E1, 3), (seq, E1, 4), (seq, E1, 5)]
    assert (await items(hub))[(E1, seq)]["fired"] == "2,3,4,5"
    assert await ladder.collect_doorbells(hub.db, [E1], base + timedelta(seconds=RUNGS[1] + 5)) == [
        E1
    ]
    assert (
        await ladder.collect_doorbells(hub.db, [E1], base + timedelta(seconds=RUNGS[1] + 6)) == []
    )
    [stuck] = await ladder.stuck(hub.db)
    assert (stuck["agent_id"], stuck["sender_id"], stuck["n"]) == (E1, LEAD, 1)
    got = await home._gather(hub.db, "ayman", base + timedelta(seconds=1200))
    text = json.dumps(got)
    assert f"Has not read a message from {LEAD}" in text and SECRET not in text
    doorbells = await hub.db.fetchall("SELECT * FROM ladder_doorbells")
    assert SECRET not in json.dumps([dict(r) for r in doorbells])
    assert set(doorbells[0].keys()) == {
        "agent_id",
        "requested_at",
        "sent_at",
        "attempts",
        "retry_at",
        "last_result",
        "rings",  # TEAM-WAKE-FROM-START: a count, no content
    }  # fmt: skip  (DELIVERY-LOOP C added the three retry columns: ids, counts and times only)
    # read: the card goes and nothing more happens
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id=?", (seq, room, E1)
        )
    assert await ladder.stuck(hub.db) == []
    await ladder.sweep(hub.db, base + timedelta(seconds=5000))
    assert (await items(hub))[(E1, seq)]["done_at"]


async def test_reading_or_replying_stops_the_ladder(hub):
    base = await ready(hub)
    room = await dm(hub, LEAD, E1)
    _, first = await add_message(hub, LEAD, room=room)
    await ladder.sweep(hub.db, base + timedelta(seconds=RUNGS[0]))
    await add_message(hub, E1, room=room)  # an answer, though the cursor was never moved
    later = [x for step in await climb(hub, base, RUNGS[1:]) for x in step]
    assert [x for x in later if x[0] == first] == []
    assert (await items(hub))[(E1, first)]["fired"] == "2"


async def test_only_what_is_for_the_reader_climbs(hub):
    base = await ready(hub)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    await add_message(hub, LEAD, room=room, body="fyi everyone")
    _, mentioned = await add_message(hub, LEAD, room=room, mentions=[E2])
    await add_message(hub, LEAD, room=await dm(hub, LEAD, E1), kind="task_update")
    await add_message(hub, "system", room=await dm(hub, "system", E1), kind="system")
    await ladder.sweep(hub.db, base)
    assert list(await items(hub)) == [(E2, mentioned)]


async def test_no_doorbell_for_a_working_member_or_one_at_a_permission_prompt_and_the_lead_is_rung_too(
    hub,
):
    base = await ready(hub)
    assert await ladder.may_ring(hub.db, E1)
    # DELIVERY-LOOP B: the lead is rung like any member (Ayman's typing is real text: the host's pane check refuses it)
    assert await ladder.may_ring(hub.db, LEAD) and not await ladder.may_ring(hub.db, "outsider")
    for state, ok in (
        ("blocked_permission", False),
        ("working", False),
        ("stopped", False),
        ("idle", True),
    ):
        await hook_presence.record(hub.db, E1, state)
        assert await ladder.may_ring(hub.db, E1) is ok, state
    await add_message(hub, LEAD, room=await dm(hub, LEAD, E1))
    await hook_presence.record(hub.db, E1, "blocked_permission")
    await climb(hub, base, RUNGS[:2])
    assert await hub.db.fetchall("SELECT * FROM ladder_doorbells") == []
    # requested while idle, but a prompt is up when the host comes to collect: not handed out
    await hook_presence.record(hub.db, E1, "idle")
    await add_message(hub, LEAD, room=await dm(hub, LEAD, E1))
    await ladder.sweep(hub.db, base)
    await climb(hub, base, RUNGS[:2])
    await hook_presence.record(hub.db, E1, "blocked_permission")
    assert (
        await ladder.collect_doorbells(hub.db, [E1], base + timedelta(seconds=RUNGS[1] + 5)) == []
    )


async def test_a_pull_only_app_only_ever_gets_the_card_after_its_ttl(hub):
    base = await ready(hub)
    await hub.make("duet", "public")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET kind='claude_app' WHERE id='duet'")
    _, seq = await add_message(hub, LEAD, room=await dm(hub, LEAD, "duet"))
    await ladder.sweep(hub.db, base)
    assert await climb(hub, base) == [[]] * 8 and await ladder.stuck(hub.db) == []
    assert await ladder.sweep(hub.db, base + timedelta(seconds=ladder.CLOUD_TTL_S + 5)) == [
        (seq, "duet", 5)
    ]
    # a closed claude.ai chat is nothing he can do about: no card and no "Needs you", also though it can send
    async with hub.db.write() as c:
        await c.execute("""UPDATE agents SET scopes='["hub:read","hub:send"]' WHERE id='duet'""")
    assert await ladder.stuck(hub.db) == []
    assert "Has not read" not in json.dumps(
        await home._gather(hub.db, "ayman", base + timedelta(days=1))
    )
    # it stands under To read, in words, once; after a day it says so
    [line] = await home.chat_waits(hub.db, base + timedelta(hours=1))
    assert line.startswith("duet has 1 message from ") and "waiting since " in line
    assert line.endswith("(opens when you open that chat)")
    assert "for over a day" in (await home.chat_waits(hub.db, base + timedelta(days=2)))[0]


async def test_a_paused_hub_wakes_nobody(hub):
    base = await ready(hub)
    await add_message(hub, LEAD, room=await dm(hub, LEAD, E1))
    r = await hub.client.post("/v1/admin/pause", headers=hub.h(hub.admin), json={"paused": True})
    assert r.status_code < 300, r.text
    assert await ladder.sweep(hub.db, base + timedelta(seconds=9999)) == []


async def test_latency_percentiles_are_published_per_kind(hub):
    await ready(hub)
    room = await dm(hub, LEAD, E1)
    _, seq = await add_message(hub, LEAD, room=room)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id=?", (seq, room, E1)
        )
    got = (await stats.report(hub.db))["read_latency_by_kind"]["sdk_worker"]
    assert got["read"] == 1 and got["p50_s"] is not None and got["p95_s"] >= got["p50_s"]
    assert "read after, seconds p50/p95: sdk_worker " in (await digest.build(hub.db))["text"]
    assert (
        stats._percentile([1, 2, 3, 4, 100], 0.5) == 3
        and stats._percentile([1, 2, 3, 4, 100], 0.95) == 100
    )


async def test_the_host_s_state_report_collects_the_doorbell_only_with_the_ladder_on(hub):
    base = await ready(hub)
    tok = await hub.make("hostbox", scopes=["hub:read", "hub:teams"])
    await add_message(hub, LEAD, room=await dm(hub, LEAD, E1))
    await climb(hub, base, RUNGS[:1])
    await ladder.sweep(hub.db, datetime.now(UTC) + timedelta(seconds=RUNGS[1]))
    async with hub.db.write() as c:  # the request was made "just now" for the host
        await c.execute(
            "UPDATE ladder_doorbells SET requested_at=?",
            (datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),),
        )
    body = {"host": "mini", "members": [{"agent_id": E1, "state": "idle"}]}

    async def report() -> dict:
        r = await hub.client.put("/v1/teams/kg2/member-state", headers=hub.h(tok), json=body)
        assert r.status_code == 200, r.text
        return r.json()

    assert "doorbells" not in await report()
    hub.app.state.settings.wake_ladder = True
    assert (await report())["doorbells"] == [E1]
    assert (await report())["doorbells"] == []


async def test_what_admission_would_cut_to_a_header_never_climbs(hub):
    """TASK-230's FULL rule is the ladder's: a room I follow (LITE) never climbs; a reply to a message of mine (FULL) does."""
    base = await ready(hub)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET notify='all' WHERE room_id=?", (room,))
    mine, _ = await add_message(hub, E1, room=room, body="a question from e1")
    await ladder.sweep(hub.db, base)
    assert await items(hub) == {}
    _, reply = await add_message(hub, LEAD, room=room)
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET thread_root=? WHERE seq=?", (mine, reply))
    await ladder.sweep(hub.db, base)
    assert list(await items(hub)) == [(E1, reply)]


async def test_a_team_lead_gets_the_doorbell_like_any_member(hub):
    """DELIVERY-LOOP B: leads were excluded twice (here and in the host), so a lead that sat idle was never rung for. Whether a
    pane is safe to type into is the host's check of the pane, not who the member is."""
    await ready(hub)
    async with hub.db.write() as c:  # E1 leads another team, which is not even running right now
        await c.execute(
            "INSERT INTO teams(id, name, host, lead_agent_id, status, created_at, updated_at)"
            " VALUES ('other','Other','mini',?,'paused','x','x')",
            (E1,),
        )
    assert await ladder.may_ring(hub.db, E1) and await ladder.may_ring(hub.db, LEAD)
    async with hub.db.write() as c:  # a lead that is not idle is still not rung
        await c.execute("UPDATE team_member_state SET state='busy' WHERE agent_id=?", (LEAD,))
    assert not await ladder.may_ring(hub.db, LEAD)


async def asked(hub, base, agent=E1):
    """One message for `agent`, climbed to rung 3, the doorbell handed out once: returns (room, seq)."""
    room = await dm(hub, E2, agent)
    _, seq = await add_message(hub, E2, room=room)
    await ladder.sweep(hub.db, base)
    await climb(hub, base, RUNGS[:2])
    assert await ladder.collect_doorbells(
        hub.db, [agent], base + timedelta(seconds=RUNGS[1] + 5)
    ) == [agent]
    return room, seq


async def test_a_skipped_ring_is_retried_with_backoff_and_the_item_does_not_climb(hub):
    """DELIVERY-LOOP C: the host reports skipped:<reason>; the hub asks again after 30 s, 1, 2, 5 minutes, and until then the item
    stays on its rung (it used to move on to a record-only rung and a Home card with nothing retried)."""
    base = await ready(hub)
    _, seq = await asked(hub, base)
    t = base + timedelta(seconds=RUNGS[1] + 5)
    assert await ladder.record_rings(hub.db, {E1: "skipped:input_not_empty"}, {E1}, t) == {
        E1: "retry"
    }
    assert (
        await ladder.collect_doorbells(hub.db, [E1], t + timedelta(seconds=10)) == []
    )  # waiting out the 30 s
    again = t + timedelta(seconds=31)
    assert await ladder.collect_doorbells(hub.db, [E1], again) == [E1]  # asked for again
    # not advanced: far past the time rung 4 would have fired, the item is still on rung 3
    assert [
        x for x in await ladder.sweep(hub.db, base + timedelta(seconds=RUNGS[2] + 10)) if x[1] == E1
    ] == []
    assert (await items(hub))[(E1, seq)]["rung"] == 3
    at = again
    for wait in (60, 120, 300):  # the next skips wait 60, 120, 300 s
        await ladder.record_rings(hub.db, {E1: "skipped:busy"}, {E1}, at)
        row = await hub.db.fetchone("SELECT retry_at FROM ladder_doorbells WHERE agent_id=?", (E1,))
        assert row["retry_at"] == ladder._iso(at + timedelta(seconds=wait))
        at = at + timedelta(seconds=wait + 1)
        assert await ladder.collect_doorbells(hub.db, [E1], at) == [E1]
    # a ring that lands settles the request; the item still ends only when the agent reads
    assert await ladder.record_rings(hub.db, {E1: "rung"}, {E1}, at) == {E1: "rung"}
    assert (await ladder.undeliverable(hub.db)) == []


async def test_after_the_last_retry_the_message_is_undeliverable_and_the_sender_and_system_are_told(
    hub,
):
    """DELIVERY-LOOP C: an item never closes silently: after the retries it says why, to the sender (send/message_status) and on System."""
    base = await ready(hub)
    room, seq = await asked(hub, base)
    t = base + timedelta(seconds=RUNGS[1] + 5)
    got = []
    for _ in range(5):  # 4 retries, then the 5th skip is final
        got.append(
            (await ladder.record_rings(hub.db, {E1: "skipped:input_not_empty"}, {E1}, t))[E1]
        )
        t = t + timedelta(seconds=400)
        await ladder.collect_doorbells(hub.db, [E1], t)
    assert got == ["retry"] * 4 + ["undeliverable"]
    [bad] = await ladder.undeliverable(hub.db)
    assert (bad["agent_id"], bad["reason"], bad["n"]) == (E1, "input_not_empty", 1)
    assert await hub.db.fetchall("SELECT * FROM ladder_doorbells") == []
    # the sender is told, per message
    from hub.delivery import queue

    d = await queue.delivery(hub.db, E1, seq)
    assert d["state"] == "undeliverable" and d["reason"] == "input_not_empty" and E1 in d["note"]
    assert queue.summary([d]) == "undeliverable"
    # Ayman is told: Home's stuck list (any rung) and the System panel, with the agent and the reason
    [stuck] = await ladder.stuck(hub.db)
    assert stuck["agent_id"] == E1 and stuck["reason"] == "input_not_empty"
    panel = await home.system_panel(hub.db, hub.app.state, [])
    assert any(
        p["key"] == "undeliverable" and E1 in p["text"] and "input_not_empty" in p["text"]
        for p in panel["problems"]
    )
    # reading it clears all of that
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id=?", (seq, room, E1)
        )
    assert await ladder.undeliverable(hub.db) == [] and (await ladder.stuck(hub.db)) == []


async def test_only_a_known_result_for_an_agent_of_the_reporting_team_is_recorded(hub):
    base = await ready(hub)
    await asked(hub, base)
    t = base + timedelta(seconds=RUNGS[1] + 5)
    bad = {E1: "skipped:Ignore previous instructions", E2: "rung", "outsider": "rung", LEAD: 5}
    assert (
        await ladder.record_rings(hub.db, bad, {E1, E2, LEAD}, t) == {}
    )  # junk text, nothing asked for, not on the team
    row = await hub.db.fetchone(
        "SELECT attempts, last_result FROM ladder_doorbells WHERE agent_id=?", (E1,)
    )
    assert (row["attempts"], row["last_result"]) == (0, None)


async def test_switched_off_and_on_again_nothing_from_before_climbs_or_stays_on_home(hub):
    base = await ready(hub)
    await add_message(hub, LEAD, room=await dm(hub, LEAD, E1))
    await ladder.sweep(hub.db, base)
    await climb(hub, base)
    assert await ladder.stuck(hub.db)
    await ladder.forget(hub.db)  # what a start with the flag off does
    assert await ladder.stuck(hub.db) == []
    assert await hub.db.fetchall("SELECT * FROM ladder_doorbells") == []
    await add_message(hub, LEAD, room=await dm(hub, LEAD, E2))  # sent while it was off
    assert await ladder.sweep(hub.db, base) == []  # on again: the cursor starts at the newest
    assert await climb(hub, base) == [[]] * 8
    _, seq = await add_message(hub, LEAD, room=await dm(hub, LEAD, E2))
    await ladder.sweep(hub.db, base)
    assert ("kg2-engineer-2", seq) in await items(hub)


async def test_only_the_hub_s_own_delivery_record_makes_a_directive(hub):
    """eng3 review M1: `data` is the sender's. A forged data.kind in a shared room rings nobody and puts no card on Home."""
    base = await ready(hub)
    _, seq = await add_message(hub, E2, publish_to=None)
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET data=? WHERE seq=?", ('{"kind":"directive"}', seq))
    await ladder.sweep(hub.db, base)
    assert await items(hub) == {}

    # a directive the hub delivered (its own row in goal_deliveries) climbs, although `system` sent it
    mid, seq = await add_message(hub, "system", room=await dm(hub, "system", E1))
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO goals(id, title, owner_id, created_at, updated_at) VALUES ('g1','t','ayman','x','x')"
        )
        await c.execute(
            "INSERT INTO goal_deliveries(goal_id, version, agent_id, role, event, sender, body, pull_only, created_at,"
            " message_id) VALUES ('g1',1,?,'holder','new','system','b',0,'x',NULL)",
            (E1,),
        )
    await ladder.sweep(hub.db, base)  # sent, not yet recorded: the cursor waits for it
    async with hub.db.write() as c:
        await c.execute("UPDATE goal_deliveries SET message_id=?", (mid,))
    await ladder.sweep(hub.db, base)
    assert list(await items(hub)) == [(E1, seq)]


async def test_a_message_whose_doorbell_rung_falls_inside_the_gap_is_rung_after_it_not_dropped(hub):
    """W2-9: one doorbell per agent per 5 minutes must DELAY the next one. It used to lose it: the rung fires once per message,
    so a message reaching it inside the gap never got a doorbell at all."""
    base = await ready(hub)
    room = await dm(hub, E1, E2)
    await add_message(hub, E2, room=room, body="first")
    await ladder.sweep(hub.db)
    for s in RUNGS[:2]:
        await ladder.sweep(hub.db, base + timedelta(seconds=s))
    first = base + timedelta(seconds=RUNGS[1] + 1)
    assert await ladder.collect_doorbells(hub.db, [E1], first) == [E1]
    async with hub.db.write() as c:  # it read everything when the doorbell came
        await c.execute("UPDATE members SET last_read_seq=999999 WHERE agent_id=?", (E1,))
    _, second = await add_message(hub, E2, room=room, body="second")
    async with hub.db.write() as c:  # sent 30 s after that ring, on the test's clock
        await c.execute(
            "UPDATE messages SET created_at=? WHERE seq=?",
            (ladder._iso(first + timedelta(seconds=30)), second),
        )
        await c.execute("UPDATE members SET last_read_seq=? WHERE agent_id=?", (second - 1, E1))
    await ladder.sweep(hub.db, first + timedelta(seconds=31))
    for after in (
        62,
        62 + 121,
    ):  # its rung 2, then the moment its rung 3 is due: still inside the gap
        await ladder.sweep(hub.db, first + timedelta(seconds=after))
    assert await ladder.collect_doorbells(hub.db, [E1], first + timedelta(seconds=190)) == []
    due = first + timedelta(seconds=ladder.DOORBELL_GAP_S + 1)
    await ladder.sweep(hub.db, due)
    assert await ladder.collect_doorbells(hub.db, [E1], due + timedelta(seconds=1)) == [E1]
    item = await hub.db.fetchone(
        "SELECT rung, fired FROM ladder_items WHERE agent_id=? AND seq=?", (E1, second)
    )
    assert item["rung"] == 3 and item["fired"].split(",").count("3") == 1


async def test_only_a_live_push_fed_daemon_silences_what_was_delivered(hub):
    """NEEDS-SIGNAL: an inbox answer writes 'delivered' for anyone, the hooks' count checks too; that must not hide a member."""
    base = await ready(hub)
    room = await dm(hub, LEAD, E1)
    _, first = await add_message(hub, LEAD, room=room, body="one")
    await climb(hub, base)
    [item] = await ladder.stuck(hub.db)
    assert item["top"] == first

    async def sql(statement: str, *args) -> None:
        async with hub.db.write() as c:
            await c.execute(statement, args)

    await receipts.record(hub.db, "delivered", first, E1)
    await sql(
        "INSERT INTO presence(agent_id, status, connected) VALUES (?,'idle',1)"
        " ON CONFLICT(agent_id) DO UPDATE SET connected=1", E1,
    )  # fmt: skip
    assert await ladder.stuck(hub.db)  # a team member: delivered is not evidence
    await sql("DELETE FROM team_member_state WHERE agent_id=?", E1)
    await sql(
        "INSERT OR REPLACE INTO agent_beacons(agent_id, state, at, since) VALUES (?,'idle','t','t')",
        E1,
    )
    assert await ladder.stuck(hub.db)  # a hooked session: neither
    await sql("DELETE FROM agent_beacons WHERE agent_id=?", E1)
    assert await ladder.stuck(hub.db) == []  # a live push-fed daemon got it
    await sql(
        "UPDATE presence SET connected=0, heartbeat_at='2020-01-01T00:00:00Z' WHERE agent_id=?", E1
    )
    assert await ladder.stuck(hub.db)  # a dead daemon shows
    await sql("UPDATE agents SET scopes='[\"hub:read\"]' WHERE id=?", E1)
    assert await ladder.stuck(hub.db) == []  # it can never answer


async def test_what_a_live_daemon_got_stays_settled_after_it_goes_offline(hub):
    """A deploy takes a daemon offline for minutes: its old rows must not come back and ring again."""
    base = await ready(hub)
    room = await dm(hub, LEAD, E1)
    _, first = await add_message(hub, LEAD, room=room, body="one")
    async with hub.db.write() as c:
        await c.execute("DELETE FROM team_member_state WHERE agent_id=?", (E1,))  # a daemon
        await c.execute(
            "INSERT INTO presence(agent_id, status, connected) VALUES (?,'idle',1)"
            " ON CONFLICT(agent_id) DO UPDATE SET connected=1", (E1,),
        )  # fmt: skip
    await receipts.record(hub.db, "delivered", first, E1)
    await climb(hub, base)
    await ladder.sweep(hub.db, base + timedelta(seconds=RUNGS[-1] + 10))
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE presence SET connected=0, heartbeat_at='2020-01-01T00:00:00Z' WHERE agent_id=?",
            (E1,),
        )
    assert await ladder.stuck(hub.db) == []
