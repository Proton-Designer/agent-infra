"""Defects found in review, each as the case that showed it: what an agent or outside text could silence, versions, moves between
calendars, merges, retention."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hub.items import store
from hub.items.store import Seen
from tests.items.conftest import CAL, Ev, World, flight, local

MIN = timedelta(minutes=1)
H, DAY = timedelta(hours=1), timedelta(days=1)


async def only(world: World):
    (item,) = await world.items()
    return item


async def gone(world: World, cal: str, *events: str) -> list[store.Result]:
    """A full listing of `cal` that has none of these any more, and the source confirms it."""
    listing = store.FullListing(
        calendar_id=cal,
        since=world.now - H,
        until=world.now + 30 * DAY,
        event_ids=frozenset(),
        complete=True,
    )
    async with world.db.write() as c:
        out = await store.cancel_missing(c, listing, events, world.now)
        for result in out:
            await world.sender.plan(c, result, world.now)
    return out


# ---- an agent cannot silence a critical call
async def test_an_agent_cannot_close_as_if_ayman_had_acted(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(12))
    item = await only(world)
    with pytest.raises(ValueError):
        async with world.db.write() as c:
            await store.close(c, item["id"], store.OWNER_ACTED, "some-agent", world.now)
    await world.run(local(16))
    assert len(world.told()) == 2


async def test_an_agent_cannot_call_off_an_item(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(12))
    item = await only(world)
    with pytest.raises(store.BadMove):
        async with world.db.write() as c:
            await store.move(c, item["id"], "cancelled", "some-agent", world.now)
    await world.run(local(16))
    assert len(world.told()) == 2


async def test_a_call_closed_by_an_agent_weeks_ahead_is_not_purged_before_it_happens(world):
    start = local(15, day=28, month=3)
    e = Ev("e", start, critical=True)
    await world.see(e.seen())
    world.events.append(e)
    async with world.db.write() as c:
        await store.close(c, (await _first(c))["id"], "prepared", "some-agent", world.now)
        assert await store.purge(c, start - DAY) == 0
    world.now = start - DAY
    await world.run(start + H)
    assert [t for t, _ in world.told()][-2:] == [start - H, start - 15 * MIN]


async def _first(c):
    async with c.execute("SELECT * FROM items") as cur:
        return await cur.fetchone()


async def test_an_agents_report_never_moves_or_raises_the_real_item(world):
    """The candidate is the older of the two. Its time and its urgency are an agent's word."""
    claim = Seen(
        kind="report",
        aliases=(),
        seen_at=world.now,
        severity="critical",
        title="call",
        start_at=local(20),
    )
    candidate = (await world.see(claim)).item_id
    assert candidate
    await world.run(local(10, 5))
    e = Ev("e", local(15), critical=True, updated=local(9))
    other = Ev("o", local(16), alert=True, updated=local(9))
    world.events += [e, other]
    await world.run(local(10, 10))
    async with world.db.write() as c:
        real = await store.attach(c, candidate, [store.calendar_alias(CAL, "e")], world.now)
        kept = await store.get(c, real)
        assert kept and kept.start_at == local(15)  # at once, not when the calendar is read again
    second = (await world.see(claim)).item_id
    async with world.db.write() as c:
        await store.attach(c, second or "", [store.calendar_alias(CAL, "o")], world.now)
    e.start, e.updated = local(14), local(10, 5)  # a version older than the report
    await world.run(local(17))
    rows = {r["id"]: r for r in await world.items()}
    assert rows[real]["start_at"] == store.iso(local(14)) and len(rows) == 2
    assert [r["severity"] for r in rows.values() if r["id"] != real] == ["ordinary"]
    assert [t for t, _ in world.told()] == [local(10, 10), local(13), local(13, 45)]


async def test_what_an_agent_guessed_is_overwritten_by_any_source(world):
    """Also by a mail that is older than the agent's report."""
    claim = Seen(kind="report", aliases=(), seen_at=world.now, start_at=local(20))
    candidate = (await world.see(claim)).item_id
    async with world.db.write() as c:
        await store.attach(c, candidate or "", flight(world.now).aliases, world.now)
    await world.see(flight(local(9), start=local(19)))
    assert (await only(world))["start_at"] == store.iso(local(19))


# ---- versions
async def test_a_mail_about_a_call_does_not_hide_the_move_it_announces(world):
    """ "Updated invitation" is sent a few seconds after the event changed, and says nothing the hub reads but the uid."""
    e = Ev("e", local(15), critical=True, updated=local(9))
    world.events.append(e)
    await world.run(local(12))
    old = e.start
    e.start, e.updated = local(17), local(12)
    seen_at = local(12) + timedelta(seconds=5)
    note = Seen(
        kind="mail",
        aliases=(store.ical_alias("uid-e", old), ("gmail", "g1")),
        seen_at=seen_at,
        outside=True,
    )
    await world.see(note)
    await world.run(local(18))
    assert [t for t, _ in world.told()] == [local(12), local(16), local(16, 45)]


async def test_an_old_mail_does_not_bring_back_what_was_called_off_since(world):
    await world.see(flight(local(8), "C40", start=local(18)))
    await world.see(flight(local(9, 30), status="cancelled"))
    late = await world.see(flight(local(9), start=local(19)))
    assert late.changed == frozenset() and (await only(world))["state"] == "cancelled"


# ---- moved between calendars
async def test_a_call_moved_to_another_calendar_is_on(world):
    """The old calendar is read first: gone there, and only then seen on the new one."""
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(12))
    world.events.clear()
    assert len(await gone(world, CAL, "e")) == 1
    await world.run(local(12, 1))
    world.events.append(Ev("e", local(15), critical=True, cal="other@example.test"))
    await world.run(local(16))
    assert (await only(world))["state"] == "open"
    assert [t for t, _ in world.told()][-2:] == [local(14), local(14, 45)]


async def test_what_the_airline_called_off_stays_off_while_the_calendar_still_shows_it(world):
    start = local(15)
    world.events.append(Ev("e", start, critical=True))
    both = (store.flight_alias("AB1234", "2027-02-10"), store.ical_alias("uid-e", start))
    await world.run(local(11))
    off = Seen(kind="flight", aliases=both, seen_at=local(11), detail={"status": "cancelled"})
    world.mail.append((local(11), off))
    await world.run(local(16))
    assert (await only(world))["state"] == "cancelled" and len(world.told()) == 1


# ---- merges
@pytest.mark.parametrize("state", ["canceled", "sent"])
async def test_an_old_notice_of_the_merged_item_does_not_take_the_place_of_a_reminder(world, state):
    """The newer item had moved once: what was said or withdrawn about its old time is no reminder of the time both have."""
    start = local(15)
    a = await world.see(
        Seen(kind="mail", aliases=(("gmail", "g1"),), seen_at=local(9), start_at=start)
    )
    world.now += MIN
    alias = store.calendar_alias(CAL, "e")
    old = Seen(
        kind="calendar", aliases=(alias,), seen_at=local(9), start_at=local(11), severity="critical"
    )
    b = await world.see(old)
    assert b.item_id
    async with world.db.write() as c:  # its reminders for 11:00
        cur = await c.execute("UPDATE item_outbox SET state=? WHERE item_id=?", (state, b.item_id))
        assert cur.rowcount == 2
    await world.see(Seen(kind="calendar", aliases=(alias,), seen_at=local(9, 30), start_at=start))
    got = await world.see(Seen(kind="mail", aliases=(("gmail", "g1"), alias), seen_at=local(9, 30)))
    assert got.item_id == a.item_id
    world.calendar_ok = False  # the item is all there is
    async with world.db.write() as c:
        await store.collector_off(c, "calendar")
    await world.run(local(16))
    assert [t for t, _ in world.told()][-2:] == [local(14), local(14, 45)]


@pytest.mark.parametrize("first", ["gone", "alive"])
async def test_a_merge_with_a_live_copy_says_no_cancelled(world, first):
    """One copy is off and its notice still settles; the other copy turns out to be the same call."""
    one, two = Ev("e1", local(15), uid="u1"), Ev("e2", local(15), uid="u2", cal="two@example.test")
    for e in (one, two):
        await world.see(e.seen())
        world.now += timedelta(seconds=1)
    off = one if first == "gone" else two
    await gone(world, off.cal, off.id)
    assert "waiting" in [r["state"] for r in await world.rows()]
    link = Seen(
        kind="mail",
        aliases=(*one.seen().aliases, *two.seen().aliases, ("gmail", "g1")),
        seen_at=local(9),
    )
    async with world.db.write() as c:
        await store.attach(c, (await _first(c))["id"], link.aliases, world.now)
    world.calendar_ok = False
    async with world.db.write() as c:
        await store.collector_off(c, "calendar")
    await world.run(local(16))
    assert (await only(world))["state"] == "open"
    assert world.told() == []


@pytest.mark.parametrize("first", ["flight", "calendar"])
async def test_a_merge_with_a_flight_that_was_called_off_ends_the_reminders(world, first):
    cal = Ev("e", local(15), critical=True)
    world.events.append(cal)
    plane = flight(local(9), "C40", start=local(15))
    for seen in (plane, cal.seen()) if first == "flight" else (cal.seen(), plane):
        await world.see(seen)
        world.now += timedelta(seconds=1)
    await world.run(local(10, 30))
    await world.see(flight(local(10, 30), status="cancelled"))
    await world.run(local(10, 40))
    async with world.db.write() as c:
        items = await world.db.fetchall("SELECT id FROM items WHERE kind='calendar'")
        await store.attach(c, items[0]["id"], plane.aliases, world.now)
    await world.run(local(16))
    assert (await only(world))["state"] == "cancelled"
    assert [x for _, x in world.told()] == ["Cancelled: Wed Feb 10 3:00 PM flight AB1234"]


async def test_two_dates_of_a_weekly_call_share_a_link_and_stay_two_calls(world):
    link = ("meeting", "m-weekly")
    for n, start in (("w1", local(15)), ("w2", local(15, day=11))):
        seen = Ev(n, start, uid="weekly", critical=True).seen()
        await world.see(Seen(**{**vars(seen), "aliases": (*seen.aliases, link)}))
    items = await world.items()
    assert [i["start_at"] for i in items] == [store.iso(local(15)), store.iso(local(15, day=11))]
    recording = Seen(kind="recording", aliases=(link, ("gmail", "g1")), seen_at=world.now)
    assert (await world.see(recording)).item_id in {i["id"] for i in items}


# ---- flights known from the calendar
@pytest.mark.parametrize("what", ["cancelled", "time"])
async def test_a_flight_in_the_calendar_is_still_a_flight(world, what):
    start = local(15, day=14)
    e = Ev("e", start)
    world.events.append(e)
    both = (store.flight_alias("AB1234", "2027-02-14"), store.ical_alias("uid-e", start))
    known = Seen(kind="flight", aliases=both, seen_at=local(10, 5), detail={"flight": "AB1234"})
    world.mail.append((local(10, 5), known))
    detail = {"flight": "AB1234"} | ({"status": "cancelled"} if what == "cancelled" else {})
    new = Seen(
        kind="flight",
        aliases=both,
        seen_at=local(11),
        start_at=local(17, day=14) if what == "time" else None,
        detail=detail,
    )
    world.mail.append((local(11), new))
    await world.run(local(12))
    assert [t for t, _ in world.told()] == [local(11)]


# ---- outside text that cannot be stored
async def test_a_broken_character_in_a_title_does_not_stop_the_calendar(world):
    bad = "x\ud800y"
    seen = Seen(
        kind="mail",
        aliases=(("message_id", f"<{bad}@example.test>"),),
        seen_at=world.now,
        title=bad,
        place=bad,
        detail={"gate": bad},
    )
    first = await world.see(seen)
    assert first.created and (await world.see(seen)).item_id == first.item_id
    assert (await only(world))["title"].startswith("x")


# ---- retention
async def test_the_hubs_own_items_are_never_purged(world):
    """He ticks an alarm off as done; the next outage a month later still has an item to hang on."""
    world.mail_ok = False
    await world.run(local(11))
    assert len(world.told()) == 1
    async with world.db.write() as c:
        async with c.execute("SELECT id FROM items WHERE kind='system'") as cur:
            (row,) = await cur.fetchall()
        await store.note(c, row["id"], "ayman", {"ack": "got_it"}, world.now)
        await store.owner_acted(c, row["id"], world.now)
        await store.collector_ok(c, "mail", world.now)
        later = world.now + 40 * DAY
        await store.purge(c, later)
        async with c.execute("SELECT COUNT(*) FROM item_changes") as cur:
            assert tuple(await cur.fetchone() or ()) == (0,)  # its history does not grow for ever
    world.now = later
    await world.run(later + H)
    assert len(world.told()) == 2
