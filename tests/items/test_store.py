"""The board's rows: identity, states, merges, retention, and what the database itself refuses."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from hub.items import store
from hub.items.store import MOVES, BadMove, FullListing, Seen
from tests.items.conftest import CAL, flight, local

NOW = local(10)
H, DAY = timedelta(hours=1), timedelta(days=1)
STATES = tuple(MOVES)


def call(start: datetime = NOW + 5 * H, event: str = "e1", uid: str = "u1", **kw) -> Seen:
    kw.setdefault("seen_at", NOW)
    return Seen(
        kind="calendar",
        aliases=(store.calendar_alias(CAL, event), store.ical_alias(uid, NOW + 5 * H)),
        start_at=start,
        **kw,
    )


def mail(n: str = "m1", **kw) -> Seen:
    return Seen(kind="mail", aliases=(("gmail", n),), seen_at=NOW, outside=True, **kw)


def listing(*events: str, cal: str = CAL) -> FullListing:
    return FullListing(
        calendar_id=cal,
        since=NOW - H,
        until=NOW + 30 * DAY,
        event_ids=frozenset(events),
        complete=True,
    )


async def put(db, seen: Seen, now: datetime = NOW) -> store.Result:
    async with db.write() as c:
        return await store.upsert(c, seen, now)


async def made(db, seen: Seen, now: datetime = NOW) -> str:
    got = await put(db, seen, now)
    assert got.created and got.item_id
    return got.item_id


async def item(db, item_id: str | None):
    return await db.fetchone("SELECT * FROM items WHERE id=?", (item_id,))


async def queue(db, item_id: str, state: str, slot: str = "60", revision: int = 1, **kw) -> str:
    """A row of the outbox, written directly."""
    row = {
        "id": store.new_id(),
        "item_id": item_id,
        "purpose": "reminder",
        "revision": revision,
        "slot": slot,
        "push_id": f"{item_id}{revision}{slot}{kw.get('purpose', '')}",
        "text": "x",
        "full": "x",
        "class": "now",
        "critical": 1,
        "send_at": store.iso(NOW + 4 * H),
        "expires_at": store.iso(NOW + 5 * H),
        "state": state,
        "updated_at": store.iso(NOW),
        **kw,
    }
    async with db.write() as c:
        marks = ",".join("?" * len(row))
        await c.execute(
            f"INSERT INTO item_outbox({','.join(row)}) VALUES ({marks})",  # noqa: S608
            tuple(row.values()),
        )
    return row["id"]


async def outbox(db) -> dict[str, tuple[str, int]]:
    rows = await db.fetchall("SELECT * FROM item_outbox")
    return {r["id"]: (r["state"], r["at_service"]) for r in rows}


# ---- states
async def _in_state(db, state: str) -> str:
    got = await made(db, mail())
    async with db.write() as c:
        await c.execute("UPDATE items SET state=?, outcome='x' WHERE id=?", (state, got))
    assert got
    return got


@pytest.mark.parametrize(("old", "new"), [(a, b) for a in STATES for b in STATES if b in MOVES[a]])
async def test_allowed_move(db, old, new):
    item_id = await _in_state(db, old)
    async with db.write() as c:
        await store.move(c, item_id, new, "hub", NOW)
    row = await item(db, item_id)
    assert row["state"] == new
    assert (row["closed_at"] is not None) == (new in ("closed", "cancelled"))
    if new == "open":
        assert row["outcome"] is None and row["owner_id"] is None
    last = await db.fetchone("SELECT * FROM item_changes ORDER BY id DESC LIMIT 1")
    assert json.loads(last["what"]) == {"state": [old, new]}


@pytest.mark.parametrize(
    ("old", "new"), [(a, b) for a in STATES for b in (*STATES, "nonsense") if b not in MOVES[a]]
)
async def test_refused_move(db, old, new):
    item_id = await _in_state(db, old)
    with pytest.raises(BadMove):
        async with db.write() as c:
            await store.move(c, item_id, new, "hub", NOW)
    assert (await item(db, item_id))["state"] == old


# ---- what the database refuses
async def test_an_alias_belongs_to_one_item(db):
    a, b = await put(db, mail("a")), await put(db, mail("b"))
    assert a.item_id != b.item_id
    with pytest.raises(sqlite3.IntegrityError):
        async with db.write() as c:
            await c.execute(
                "INSERT INTO item_aliases(source, outside_id, item_id) VALUES ('gmail','a',?)",
                (b.item_id,),
            )


async def test_one_row_per_notice(db):
    a = await made(db, mail())
    await queue(db, a, "sent")
    with pytest.raises(sqlite3.IntegrityError):
        await queue(db, a, "waiting", push_id="another")
    with pytest.raises(sqlite3.IntegrityError):  # the same push id under another key
        await queue(db, a, "waiting", slot="15", push_id=f"{a}160")


async def test_one_claim_per_act_and_target(db):
    a = await made(db, mail())
    sql = (
        "INSERT INTO item_actions(item_id, act, target, agent_id, claimed_at)"
        " VALUES (?,'reply','t','one','x')"
    )
    async with db.write() as c:
        await c.execute(sql, (a,))
    with pytest.raises(sqlite3.IntegrityError):
        async with db.write() as c:
            await c.execute(sql, (a,))


async def test_unknown_kind_source_or_naive_time_raises(db):
    for bad in (
        Seen(kind="gossip", aliases=(("gmail", "x"),), seen_at=NOW),
        Seen(kind="mail", aliases=(("fax", "x"),), seen_at=NOW),
        Seen(kind="mail", aliases=(("gmail", ""),), seen_at=NOW),
        Seen(kind="mail", aliases=(("gmail", "x"),), seen_at=NOW.replace(tzinfo=None)),
    ):
        with pytest.raises(ValueError):
            await put(db, bad)
    assert await db.fetchall("SELECT 1 FROM items") == []


# ---- upsert
async def test_any_known_alias_is_the_same_item_and_new_ones_are_attached(db):
    a = await put(db, call())
    assert a.created and a.changed == frozenset()
    invite = Seen(
        kind="mail",
        aliases=(store.ical_alias("u1", NOW + 5 * H), ("meeting", "m9"), ("gmail", "g1")),
        seen_at=NOW,
        title="invitation",
    )
    b = await put(db, invite)
    assert (b.item_id, b.created) == (a.item_id, False)
    recording = Seen(kind="recording", aliases=(("meeting", "m9"), ("gmail", "g2")), seen_at=NOW)
    assert (await put(db, recording)).item_id == a.item_id
    assert len(await db.fetchall("SELECT 1 FROM item_aliases")) == 5
    assert (await item(db, a.item_id))["kind"] == "calendar"


@pytest.mark.parametrize(
    ("again", "changed"),
    [
        (dict(start=NOW + 7 * H), "time"),
        (dict(end_at=NOW + 9 * H), "time"),
        (dict(all_day=True), "time"),
        (dict(place="Room 5"), "place"),
        (dict(place=""), "place"),
        (dict(detail={"gate": "B7"}), "gate"),
        (dict(detail={"status": "delayed"}), "status"),
        (dict(start=NOW + 7 * H, place="Room 5"), "time place"),
        (dict(title="Another title"), ""),
        (dict(detail={"rsvps": 3}), ""),
        (dict(severity="critical"), ""),
        (dict(), ""),
    ],
    ids=str,
)
async def test_only_time_place_gate_and_status_are_material(db, again, changed):
    known = {
        "title": "call",
        "place": "Room 4",
        "end_at": NOW + 6 * H,
        "detail": {"gate": "C40", "status": "on time"},
    }
    a = await made(db, call(**known))
    waiting = await queue(db, a, "waiting")
    held = await queue(db, a, "scheduled", slot="15", at_service=1)
    b = await put(db, call(**{**known, **again}), NOW + timedelta(minutes=1))
    assert (b.changed, b.revived) == (frozenset(changed.split()), False)
    row = await item(db, a)
    assert row["revision"] == (2 if changed else 1)
    gone = {waiting: ("canceled", 0), held: ("canceled", 1)}  # 1: still to be withdrawn there
    kept = {waiting: ("waiting", 0), held: ("scheduled", 1)}
    assert await outbox(db) == (gone if changed else kept)
    if changed:
        assert b.was_start == NOW + 5 * H


async def test_a_blank_that_is_filled_in_is_no_change(db):
    a = await put(db, flight(NOW))
    b = await put(db, flight(NOW + H, "C40", start=NOW + 8 * H))
    assert (b.item_id, b.changed) == (a.item_id, frozenset())
    c = await put(db, flight(NOW + 2 * H))  # a mail that does not say: nothing is lost
    row = await item(db, a.item_id)
    assert c.changed == frozenset() and json.loads(row["detail"])["gate"] == "C40"
    assert row["start_at"] == store.iso(NOW + 8 * H)


async def test_an_older_version_never_overwrites_a_newer_one(db):
    await put(db, flight(NOW, "C40"))
    await put(db, flight(NOW + 2 * H, "B7"))
    late = await put(db, flight(NOW + H, "C42", status="cancelled"))
    assert late.changed == frozenset()
    late = await put(db, flight(NOW + H, "C42", title="a title nobody had yet"))
    assert late.changed == frozenset()
    row = await item(db, late.item_id)
    assert json.loads(row["detail"])["gate"] == "B7" and row["state"] == "open"
    assert row["title"] == "a title nobody had yet"


async def test_severity_is_raised_by_any_source_and_lowered_by_none(db):
    a = await put(db, call())
    await put(db, call(severity="critical"))
    await put(db, call(severity="ordinary"))
    assert (await item(db, a.item_id))["severity"] == "critical"


async def test_a_closed_item_reopens_only_on_a_material_change(db):
    a = await made(db, call(place="Room 4"))
    async with db.write() as c:
        await store.close(c, a, "done", "agent-1", NOW)
    same = await put(db, call(place="Room 4", title="typo fixed"))
    assert not same.revived and (await item(db, a))["state"] == "closed"
    moved = await put(db, call(NOW + 7 * H, place="Room 4"))
    row = await item(db, a)
    assert moved.revived and (row["state"], row["revision"]) == ("open", 2)
    assert row["outcome"] is None and row["closed_at"] is None


async def test_first_seen_already_cancelled_is_nothing(db):
    assert (await put(db, flight(NOW, status="cancelled"))).item_id is None
    assert await db.fetchall("SELECT 1 FROM items") == []


async def test_flight_called_off_and_reinstated(db):
    a = await put(db, flight(NOW, "C40", start=NOW + 8 * H))
    off = await put(db, flight(NOW + H, status="cancelled"))
    assert off.changed == {"status"} and (await item(db, a.item_id))["state"] == "cancelled"
    again = await put(db, flight(NOW + H, status="cancelled"))
    assert again.changed == frozenset()
    # an old mail that says nothing about the status does not bring it back
    assert not (await put(db, flight(NOW + 2 * H, "C40"))).revived
    back = await put(db, flight(NOW + 3 * H, status="confirmed"))
    row = await item(db, a.item_id)
    assert back.revived and (row["state"], row["revision"]) == ("open", 3)


# ---- gone from the source
def test_an_incomplete_listing_cannot_be_written_down():
    args = dict(calendar_id=CAL, since=NOW, until=NOW + DAY, event_ids=frozenset())
    with pytest.raises(TypeError):
        FullListing(**args)  # type: ignore[arg-type]
    for no in (False, None, 1, "yes"):
        with pytest.raises(ValueError):
            FullListing(**args, complete=no)  # type: ignore[arg-type]


async def test_missing_and_confirmed_gone_is_cancelled(db):
    a, b, far = (
        await made(db, call(event="e1", uid="u1")),
        await made(db, call(event="e2", uid="u2")),
        await made(db, call(NOW + 60 * DAY, event="e3", uid="u3")),
    )
    held = await queue(db, a, "scheduled", at_service=1)
    async with db.write() as c:
        assert sorted(await store.suspects(c, listing())) == ["e1", "e2"]  # not the far one
        assert await store.suspects(c, listing("e1", "e2")) == []
        assert await store.suspects(c, listing(cal="other")) == []
        # e2 only moved out of the window: the source still has it
        (off,) = await store.cancel_missing(c, listing(), ["e1", "e3"], NOW)
        assert off.item_id == a and off.changed == {"status"}
        assert await store.cancel_missing(c, listing(), ["e1"], NOW) == []  # once
    row = await item(db, a)
    assert (row["state"], row["revision"]) == ("cancelled", 2)
    assert await outbox(db) == {held: ("canceled", 1)}
    for other in (b, far):
        assert (await item(db, other))["state"] == "open"


async def test_an_event_that_is_back_reopens(db):
    a = await put(db, call())
    async with db.write() as c:
        await store.cancel_missing(c, listing(), ["e1"], NOW + H)
    back = await put(db, call(), NOW + 2 * H)  # the same, as old as it was
    row = await item(db, a.item_id)
    assert back.revived and (row["state"], row["revision"]) == ("open", 3)
    assert "gone" not in json.loads(row["detail"])


async def test_a_call_an_agent_closed_is_still_called_off(db):
    a = await made(db, call())
    async with db.write() as c:
        await store.close(c, a, "prepared", "agent-1", NOW)
        assert len(await store.cancel_missing(c, listing(), ["e1"], NOW)) == 1
    assert (await item(db, a))["state"] == "cancelled"


# ---- merge
async def _two(db, **newer) -> tuple[str, str]:
    """A calendar event and a mail about it that nobody could link yet."""
    a = await made(db, call())
    return a, await made(db, mail("g1", start_at=NOW + 5 * H, **newer), NOW + H)


async def _link(db) -> store.Result:
    seen = Seen(
        kind="mail",
        aliases=(store.ical_alias("u1", NOW + 5 * H), ("gmail", "g1")),
        seen_at=NOW,
    )
    return await put(db, seen, NOW + 2 * H)


async def test_two_items_behind_one_seen_are_merged_into_the_older(db):
    a, b = await _two(db, title="from the mail", severity="critical", area="work")
    async with db.write() as c:
        await store.note(c, b, "agent-1", {"said": "hello"}, NOW)
        for item_id, agent, result in ((a, "one", None), (b, "two", "sent")):
            await c.execute(
                "INSERT INTO item_actions(item_id, act, target, agent_id, claimed_at, result)"
                " VALUES (?,'reply','t',?,'x',?)",
                (item_id, agent, result),
            )
        await c.execute(
            "INSERT INTO item_actions(item_id, act, target, agent_id, claimed_at)"
            " VALUES (?,'forward','t','two','x')",
            (b,),
        )
    got = await _link(db)
    assert got.item_id == a and await item(db, b) is None
    row = await item(db, a)
    assert (row["title"], row["severity"], row["area"]) == ("from the mail", "critical", "work")
    assert (row["kind"], row["outside"]) == ("calendar", 1)
    owners = await db.fetchall("SELECT DISTINCT item_id FROM item_aliases")
    assert [r["item_id"] for r in owners] == [a]
    acts = await db.fetchall("SELECT act, agent_id, result FROM item_actions ORDER BY act")
    assert [tuple(r) for r in acts] == [("forward", "two", None), ("reply", "two", "sent")]
    changes = await db.fetchall("SELECT item_id, what FROM item_changes ORDER BY id")
    assert {r["item_id"] for r in changes} == {a}
    texts = [json.loads(r["what"]) for r in changes]
    assert {"created": "calendar"} in texts and {"created": "mail"} in texts
    assert {"said": "hello"} in texts
    assert any(t.get("merged") == b for t in texts)


async def test_merge_moves_the_queue_without_saying_anything_twice(db):
    a, b = await _two(db)
    kept = await queue(db, a, "sent", slot="60")
    double = await queue(db, b, "scheduled", slot="60", at_service=1)  # already said: withdrawn
    redundant = await queue(db, a, "waiting", slot="15")
    said = await queue(db, b, "sent", slot="15")  # said by the newer one: the older need not
    alone = await queue(db, b, "waiting", slot="30")
    await _link(db)
    rows = {r["id"]: r for r in await db.fetchall("SELECT * FROM item_outbox")}
    assert {r["item_id"] for r in rows.values()} == {a}
    assert {i: r["state"] for i, r in rows.items()} == {
        kept: "sent",
        double: "canceled",
        redundant: "canceled",
        said: "sent",
        alone: "waiting",
    }
    assert rows[double]["at_service"] == 1
    assert rows[double]["slot"] == f"60~{b}"


async def test_merge_with_another_time_withdraws_the_newer_ones_notices(db):
    a = await made(db, call())
    b = await made(db, mail("g1", start_at=NOW + 6 * H), NOW + H)
    row = await queue(db, b, "scheduled", at_service=1)
    await _link(db)
    assert await outbox(db) == {row: ("canceled", 1)}
    assert (await item(db, a))["start_at"] == store.iso(NOW + 5 * H)


async def test_what_he_took_back_is_open_with_a_new_revision(db):
    a = await made(db, call())
    row = await queue(db, a, "waiting")
    async with db.write() as c:
        await store.owner_acted(c, a, NOW)
        await store.owner_undid(c, a, NOW)
    got = await item(db, a)
    assert (got["state"], got["outcome"], got["revision"]) == ("open", None, 2)
    assert await outbox(db) == {row: ("canceled", 0)}


async def test_merge_keeps_that_he_acted_on_either(db):
    a, b = await _two(db)
    row = await queue(db, a, "waiting")
    async with db.write() as c:
        await store.owner_acted(c, b, NOW)
    await _link(db)
    kept = await item(db, a)
    assert (kept["state"], kept["outcome"]) == ("closed", store.OWNER_ACTED)
    assert (await outbox(db))[row][0] == "canceled"


async def test_merge_keeps_the_owner(db):
    a, b = await _two(db)
    async with db.write() as c:
        await store.move(c, b, "assigned", "hub", NOW, owner_id="agent-1", turn=1)
    await _link(db)
    row = await item(db, a)
    assert (row["state"], row["owner_id"], row["turn"]) == ("assigned", "agent-1", 1)


# ---- candidates and retention
async def test_a_candidate_becomes_real_when_an_id_turns_up(db):
    got = await made(db, Seen(kind="report", aliases=(), seen_at=NOW, title="a call today?"))
    assert (await item(db, got))["state"] == "candidate"
    async with db.write() as c:
        assert await store.attach(c, got, [("gmail", "g1")], NOW) == got
    assert (await item(db, got))["state"] == "open"
    known = await put(db, mail("g1"))
    assert known.item_id == got


async def test_a_candidate_that_was_known_all_along_joins_the_older_item(db):
    known = await made(db, mail("g1"))
    got = await made(db, Seen(kind="report", aliases=(), seen_at=NOW), NOW + H)
    async with db.write() as c:
        assert await store.attach(c, got, [("gmail", "g1")], NOW) == known
    assert len(await db.fetchall("SELECT 1 FROM items")) == 1


async def _dump(db) -> list:
    tables = ("items", "item_aliases", "item_outbox", "item_actions", "item_changes")
    return [
        [tuple(r) for r in await db.fetchall(f"SELECT * FROM {t} ORDER BY 1, 2")]  # noqa: S608
        for t in (*tables, "item_tombstones", "collectors")
    ]


async def test_purge(db):
    old = await made(db, mail("old"))
    await queue(db, old, "sent")
    kept = await made(db, mail("kept"))
    past = await made(db, call(NOW + H))
    owned = await made(db, call(NOW + H, event="e2", uid="u2"))
    candidate = await made(db, Seen(kind="report", aliases=(), seen_at=NOW))
    async with db.write() as c:
        await store.close(c, old, "done", "agent-1", NOW)
        await store.move(c, owned, "assigned", "hub", NOW, owner_id="agent-1")
        assert await store.purge(c, NOW + 23 * H) == 0
        assert await store.purge(c, NOW + 27 * H) == 1  # the candidate
    assert await item(db, candidate) is None
    assert (await item(db, past))["outcome"] == "past"
    async with db.write() as c:
        assert await store.purge(c, NOW + 31 * DAY) == 1
    before = await _dump(db)
    async with db.write() as c:
        assert await store.purge(c, NOW + 31 * DAY) == 0
    assert await _dump(db) == before
    left = {r["id"] for r in await db.fetchall("SELECT id FROM items")}
    assert left == {kept, past, owned}
    assert await db.fetchall("SELECT 1 FROM item_outbox") == []
    back = await put(db, mail("old", title="again"), NOW + 40 * DAY)
    assert back == store.Result(None)
    async with db.write() as c:
        await store.purge(c, NOW + 31 * DAY + 366 * DAY)
    assert (await put(db, mail("old"), NOW + 400 * DAY)).created


async def test_a_tombstone_holds_no_id(db):
    await put(db, mail("someone@example.test"))
    async with db.write() as c:
        await c.execute("UPDATE items SET state='closed', closed_at=?", (store.iso(NOW),))
        await store.purge(c, NOW + 31 * DAY)
    (row,) = await db.fetchall("SELECT * FROM item_tombstones")
    assert len(row["key_hash"]) == 64 and "@" not in row["key_hash"]
