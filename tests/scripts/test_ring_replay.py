"""ROOM-RING-BUNDLE phase 1: the replay's rules, on made-up rings."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from hub.db.conn import Database
from hub.db.migrate import migrate
from scripts import ring_replay as rr

T0 = datetime(2026, 12, 27, 12, tzinfo=UTC)


def ev(
    s: float,
    *,
    dm=False,
    mentioned=False,
    threaded=False,
    owner=False,
    ack=False,
    body="look",
    read: float | None = None,
) -> rr.Event:
    at = None if read is None else T0 + timedelta(seconds=read)
    return rr.Event(
        int(s), T0 + timedelta(seconds=s), dm, mentioned, threaded, owner, ack, body, at
    )


def ring(s: float, *events: rr.Event, followups: int = 0) -> rr.Ring:
    return rr.Ring(T0 + timedelta(seconds=s), list(events), followups)


def said(s: float, **kw) -> rr.Ring:
    return ring(s, ev(s, mentioned=True, **kw))


def test_untagged_room_posts_stop_ringing_and_take_their_retries_with_them():
    rings = [ring(1, ev(1), followups=2), said(100)]
    assert rr.simulate(rings) == 4
    assert rr.simulate(rings, rr.keep_addressed) == 1


def test_the_first_rings_at_once_and_the_rest_of_the_window_make_one_trailing_ring():
    assert rr.simulate([said(0)], window=120) == 1
    assert rr.simulate([said(s) for s in (0, 45, 90)], window=120) == 2
    assert rr.simulate([said(0), said(45, read=60), said(90, read=100)], window=120) == 1
    assert rr.simulate([said(0), said(400)], window=120) == 2


def test_the_trailing_ring_opens_the_next_window():
    assert rr.simulate([said(s) for s in (0, 30, 130, 150)], window=120) == 3


def test_a_dm_the_owner_and_requires_ack_ring_at_once_and_take_the_collected_along():
    for urgent in (ev(60, dm=True), ev(60, owner=True), ev(60, mentioned=True, ack=True)):
        assert rr.simulate([said(0), said(30), ring(60, urgent)], window=120) == 2
    assert rr.simulate([ring(0), ring(10)], rr.keep_addressed, 120) == 2


def test_the_fyi_estimate_strips_the_address_and_the_strict_form_asks_nothing():
    thanks = ev(1, mentioned=True, body="Lead. Duet: thank you, all of it is in the ledger.")
    asks = ev(2, mentioned=True, body="Duet, engineer 2: thank you. Can you run it again?")
    work = ev(3, mentioned=True, body="Duet: take da9fdf2 instead")
    assert thanks.fyi and thanks.fyi_loose
    assert asks.fyi_loose and not asks.fyi
    assert not work.fyi_loose
    assert not ev(4, dm=True, mentioned=True, body="thanks").fyi_loose


async def test_it_reads_a_database_from_before_the_cc_column(tmp_path):
    """The live database is replayed before the migration that adds `cc` is deployed."""
    path = tmp_path / "hub.db"
    db = await Database.open(str(path))
    await migrate(db)
    async with db.write() as c:
        await c.execute("ALTER TABLE messages DROP COLUMN cc")
    await db.close()
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        assert rr.events_for(con, "system", "2026-01-01") == []
    finally:
        con.close()
