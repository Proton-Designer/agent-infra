"""The nightly run: each rule at its boundary, then a made-up year whose counts are worked out here by hand-written rules."""

import json
import random
from collections import Counter
from datetime import timedelta

import pytest

from hub.facts import card, digest, nightly
from tests.facts.rows import (
    CHICAGO,
    at,
    cell,
    dump,
    fact,
    insert,
    local,
    migrated,
    past,
    question,
    subject,
    z,
)

NOW = local(2026, 12, 28, 3)
SECOND = timedelta(seconds=1)


@pytest.fixture
async def db(tmp_path):
    async with migrated(tmp_path) as d:
        yield d


async def run(db, now=NOW, **kw):
    return await nightly.run(db, now, CHICAGO, **kw)


async def values(db, sql, *args):
    return [tuple(r) for r in await db.fetchall(sql, args)]


async def test_a_trip_ends_and_the_next_mornings_card_shows_home(db):
    said = NOW - timedelta(days=5)
    await fact(db, "ayman", "Springfield", said, attribute="home", category="home")
    trip = await fact(
        db, "ayman", "Denver", said, attribute="location", category="temporary",
        valid_from=said, valid_to=local(2026, 12, 29),
    )  # fmt: skip
    await question(db, "clash:ayman:location", said, why="clash", fact_id=trip)
    n = await run(db)
    assert n.ended == 0
    text = await cell(db, "SELECT text FROM fact_cards")
    assert "PLACE: Springfield | TRAVEL: Denver until 28 Dec 2026" in text

    n = await run(db, NOW + timedelta(days=1))
    assert n.ended == 1
    text = await card.serve(db, "s", NOW + timedelta(days=1, hours=5)) or ""
    assert "NOW 29 Dec 2026" in text
    assert "PLACE: Springfield | TRAVEL: none recorded" in text and "Denver" not in text
    assert await values(db, "SELECT value, why, ended_at FROM fact_history") == [
        ("Denver", "ended", "2026-12-29T06:00:00.000Z")
    ]
    told = await digest.build(db, NOW + timedelta(days=1, hours=5), CHICAGO)
    assert told and told.text.startswith("No longer current: your location is Denver.")


async def test_a_fact_ends_and_a_scheduled_one_starts_at_their_second(db):
    a, b = await subject(db, "Blue Kite"), await subject(db, "Harbor Cafe")
    said = NOW - timedelta(days=9)
    await fact(db, a, "live", said, valid_to=NOW)
    await fact(db, b, "live", said, valid_to=NOW + SECOND)
    new = await fact(db, b, "paused", said, state="scheduled", valid_from=NOW + SECOND)
    n = await run(db)
    assert (n.ended, n.started, n.set_aside) == (1, 0, 0)
    n = await run(db, NOW + SECOND)
    assert (n.ended, n.started, n.set_aside) == (1, 1, 0)
    assert await values(db, "SELECT id, value, state FROM facts") == [(new, "paused", "current")]


async def test_a_start_replaces_what_was_said_before_and_yields_to_what_was_said_later(db):
    a, b, c = [await subject(db, x) for x in ("Blue Kite", "Harbor Cafe", "Old Mill")]
    d0 = NOW - timedelta(days=30)
    start = NOW - timedelta(days=1)
    await fact(db, a, "live", d0)
    await fact(db, a, "paused", d0 + SECOND, state="scheduled", valid_from=start)
    await fact(db, b, "live", d0 + SECOND)
    await fact(db, b, "paused", d0, state="scheduled", valid_from=start)
    # a note with a start date is said later, but it does not outrank his own word
    await fact(db, c, "live", d0)
    await fact(db, c, "ended", d0 + SECOND, state="scheduled", valid_from=start, source="note")
    n = await run(db)
    assert (n.started, n.set_aside) == (1, 2)
    # and the note is not lost: he is asked
    assert await values(db, "SELECT topic FROM fact_questions") == [(f"clash:{c}:status",)]
    assert await values(
        db, "SELECT s.name, f.value FROM facts f JOIN fact_subjects s ON s.id=f.subject_id ORDER BY 1"
    ) == [("Blue Kite", "paused"), ("Harbor Cafe", "live"), ("Old Mill", "live")]  # fmt: skip
    assert await values(db, "SELECT value, why, ended_at FROM fact_history ORDER BY why, value") == [
        ("paused", "late", z(NOW)), ("live", "replaced", z(start)),
    ]  # fmt: skip
    (change,) = await db.fetchall("SELECT * FROM fact_changes")
    before, after = json.loads(change["before"]), json.loads(change["after"])
    assert (before["value"], after["value"], after["state"]) == ("live", "paused", "current")


async def test_two_starts_missed_while_the_hub_was_off_end_as_one_by_one(db):
    a = await subject(db, "Blue Kite")
    said = NOW - timedelta(days=30)
    for i, value in enumerate(("paused", "live", "ended")):
        await fact(db, a, value, said + i * SECOND, state="scheduled", valid_from=NOW - timedelta(days=9 - i))  # fmt: skip
    await fact(db, a, "live", said + 9 * SECOND, state="scheduled", valid_from=NOW - timedelta(days=5),
               valid_to=NOW - timedelta(days=4))  # fmt: skip
    n = await run(db)
    assert (n.started, n.set_aside) == (3, 1)
    assert await values(db, "SELECT value FROM facts") == [("ended",)]


async def test_a_fact_past_its_check_date_gets_one_question(db):
    a, b = await subject(db, "Blue Kite"), await subject(db, "Harbor Cafe")
    said = NOW - timedelta(days=90)
    fid = await fact(db, a, "live", said, check_by=NOW)
    await fact(db, b, "live", said, check_by=NOW + SECOND)
    n = await run(db)
    assert (n.unconfirmed, n.questions) == (1, 1)
    assert await values(db, "SELECT topic, why, fact_id, asked_at FROM fact_questions") == [
        (f"check:{a}:status", "check", fid, None)
    ]
    assert await values(db, "SELECT unconfirmed_since FROM facts WHERE id=?", fid) == [(z(NOW),)]
    text = await cell(db, "SELECT text FROM fact_cards")
    assert "LIVE: Blue Kite (unconfirmed since 28 Dec 2026) | Harbor Cafe" in text
    n = await run(db, NOW + timedelta(days=1))
    assert (n.unconfirmed, n.questions) == (1, 1)  # the other one, and no second for the first


async def test_what_is_kept_how_long_to_the_second(db):
    a = await subject(db, "Blue Kite")
    for days, table, row in (
        (30, "facts", dict(state="claim")),
        (60, "fact_changes", {}),
        (60, "fact_questions", {}),
        (7, "fact_card_sent", {}),
    ):
        for i, when in enumerate((NOW - timedelta(days=days), NOW - timedelta(days=days) - SECOND)):
            if table == "facts":
                # said long ago, but heard only now: it is kept from the day it was heard
                await fact(db, a, f"v{i}", at(2020, 1, 1), created_at=when, **row)
            elif table == "fact_changes":
                await insert(db, table, id=f"c{i}", subject_id=a, attribute="status", at=when)
            elif table == "fact_questions":
                await question(db, f"t{i}", at(2020, 1, 1), closed_at=when)
            else:
                await insert(db, table, session_key=f"s{i}", hash="h", at=when)
    await question(db, "open", at(2020, 1, 1))  # an open one is never dropped by age
    n = await run(db)
    assert (n.claims, n.changes, n.closed_questions, n.sent) == (1, 1, 1, 1)
    assert await values(db, "SELECT value FROM facts") == [("v0",)]
    assert await values(db, "SELECT id FROM fact_changes") == [("c0",)]
    assert await values(db, "SELECT topic FROM fact_questions ORDER BY 1") == [("open",), ("t0",)]
    assert await values(db, "SELECT session_key FROM fact_card_sent") == [("s0",)]


async def test_old_history_is_one_line_a_year(db):
    a = await subject(db, "Blue Kite")
    edge = NOW.replace(year=2025)
    said = at(2025, 1, 5)
    await past(db, a, "live", at(2025, 2, 1), said_at=said)
    await past(db, a, "Paused", at(2025, 5, 1), said_at=said + timedelta(days=40))
    await past(db, a, "paused", at(2025, 6, 1), said_at=said + timedelta(days=41))
    await past(db, a, "ended", at(2025, 7, 1), said_at=said + timedelta(days=60))
    await past(db, a, "never true", at(2025, 7, 1), why="undone")
    await past(db, a, "Spring;field -> x\ny", at(2025, 8, 1), attribute="home", category="home")
    # New Year's Eve in Chicago is already 2025 in UTC: it belongs to his 2024
    await past(db, a, "live", at(2025, 1, 1, 3))
    await past(db, a, "kept", edge)
    await past(db, a, "folded", edge - SECOND, attribute="rent")
    n = await run(db)
    assert n.folded == 8
    assert await values(db, "SELECT year, line FROM fact_years ORDER BY year") == [
        (2024, "2024: status live"),
        (2025, "2025: status live -> Paused -> ended; home Spring,field - x y; rent folded"),
    ]
    assert await values(db, "SELECT value FROM fact_history") == [("kept",)]
    # the next night adds to the line that is there
    await run(db, NOW + SECOND)
    (_, line) = (await values(db, "SELECT year, line FROM fact_years ORDER BY year"))[1]
    assert (
        line == "2025: status live -> Paused -> ended -> kept; home Spring,field - x y; rent folded"
    )


@pytest.mark.parametrize(("size", "cut"), [(300, False), (301, True)])
async def test_a_year_line_has_at_most_300_characters(db, size, cut):
    a = await subject(db, "Blue Kite")
    value = "x" * (size - len("2025: status "))
    await past(db, a, value, at(2025, 2, 1))
    await run(db)
    ((line,),) = await values(db, "SELECT line FROM fact_years")
    assert len(line) == 300 and line.endswith("…") is cut
    await past(db, a, "live", at(2025, 3, 1))
    await run(db)
    ((again,),) = await values(db, "SELECT line FROM fact_years")
    assert len(again) == 300


async def test_a_card_that_is_too_long_is_counted_and_the_last_one_stays(db):
    await run(db)
    old = await values(db, "SELECT * FROM fact_cards")
    v = await subject(db, "x" * 1200)
    await fact(db, v, "live", NOW)
    await past(db, v, "live", at(2025, 1, 5))
    n = await run(db, NOW + timedelta(days=1))
    assert n.too_long and n.card_chars > 1200
    assert n.folded == 1  # the rest of the night is not lost
    assert await values(db, "SELECT * FROM fact_cards") == old


async def test_items_are_purged_by_the_function_passed_in(db):
    async def purge(c, now):
        await c.execute("DELETE FROM fact_card_sent WHERE session_key='mine'")
        assert now == NOW
        return 4

    await insert(db, "fact_card_sent", session_key="mine", hash="h", at=NOW)
    assert (await run(db, purge=purge)).items == 4
    assert await values(db, "SELECT * FROM fact_card_sent") == []
    assert (await run(db)).items is None

    async def broken(c, now):
        await c.execute("DELETE FROM facts")
        raise RuntimeError("no")

    v = await subject(db, "Blue Kite")
    await fact(db, v, "live", NOW)
    n = await run(db, purge=broken)
    assert n.items is None and n.card_chars > 0  # its work is rolled back, the card is still built
    assert "Blue Kite" in await cell(db, "SELECT text FROM fact_cards")


# ---- a made-up year, then the clock a year ahead. The expected counts use only the rules of the design, on plain dicts.
async def _year(db, rng):
    """facts, history, claims, questions, changes and sent cards spread over 2025 and 2026."""
    t0 = at(2025, 1, 1)

    def when(days=726):
        return t0 + timedelta(seconds=rng.randrange(days * 86400))

    made = {k: [] for k in ("facts", "history", "claims", "questions", "changes", "sent")}
    for i in range(60):
        sid = await subject(db, f"V{i}", kind=rng.choice(["venture", "project", "other"]))
        for attribute in ("status", "rent"):
            category = "venture" if attribute == "status" else "money"
            for state in ("current", "scheduled"):
                if rng.random() < 0.3:
                    continue
                said = when()
                start = said + timedelta(days=rng.randrange(1, 500)) if state == "scheduled" else None  # fmt: skip
                end = (start or said) + timedelta(days=rng.randrange(1, 700)) if rng.random() < 0.4 else None  # fmt: skip
                value = rng.choice(["live", "paused", "ended"])
                check = None if value == "ended" else said + timedelta(days=90)
                row = dict(attribute=attribute, state=state, valid_from=start, valid_to=end, check_by=check)  # fmt: skip
                fid = await fact(db, sid, value, said, category=category, **row)
                made["facts"].append(dict(row, id=fid, sid=sid, said=said, value=value))
        for _ in range(rng.randrange(8)):
            ended = when()
            why = rng.choice(["replaced", "ended", "late", "undone"])
            await past(db, sid, rng.choice(["live", "paused"]), ended, why=why)
            made["history"].append((sid, ended, why))
        claimed = when()
        await fact(db, sid, "guess", claimed, state="claim", source="guess")
        made["claims"].append(claimed)
        asked, closed = when(), when() if rng.random() < 0.6 else None
        await question(db, f"name:v{i}", asked, closed_at=closed)
        made["questions"].append(closed)
        changed = when()
        await insert(db, "fact_changes", id=f"ch{i}", subject_id=sid, attribute="status", at=changed)  # fmt: skip
        made["changes"].append(changed)
        sent = when()
        await insert(db, "fact_card_sent", session_key=f"k{i}", hash="h", at=sent)
        made["sent"].append(sent)
    return made


def _expected(made, now):
    want = Counter()
    want["claims"] = sum(x < now - timedelta(days=30) for x in made["claims"])
    want["closed_questions"] = sum(x is not None and x < now - timedelta(days=60) for x in made["questions"])  # fmt: skip
    want["changes"] = sum(x < now - timedelta(days=60) for x in made["changes"])
    want["sent"] = sum(x < now - timedelta(days=7) for x in made["sent"])
    slots = {}
    for f in made["facts"]:
        slots.setdefault((f["sid"], f["attribute"]), {})[f["state"]] = f
    current, filed = [], []
    for pair in slots.values():
        cur, sch = pair.get("current"), pair.get("scheduled")
        if cur and cur["valid_to"] and cur["valid_to"] <= now:
            want["ended"] += 1
            filed.append((cur["sid"], cur["valid_to"], "ended"))
            cur = None
        if sch and sch["valid_from"] <= now:
            if cur and cur["value"] == sch["value"]:  # it only confirms what is there
                want["started"] += 1
                want["_same"] += 1
                if sch["said"] > cur["said"]:
                    cur = dict(cur, check_by=sch["check_by"], said=sch["said"])
                    if sch["valid_to"] and sch["valid_to"] != cur["valid_to"]:
                        want["_ends"] += 1  # a change of its end date, or its end
                        cur["valid_to"] = sch["valid_to"]
                    if cur["valid_to"] and cur["valid_to"] <= now:
                        filed.append((cur["sid"], cur["valid_to"], "ended"))
                        cur = None
            elif sch["valid_to"] and sch["valid_to"] <= now:
                want["set_aside"] += 1
                filed.append((sch["sid"], sch["valid_to"], "ended"))
            elif cur and cur["said"] > sch["said"]:
                want["set_aside"] += 1
                filed.append((sch["sid"], now, "late"))
            else:
                want["started"] += 1
                if cur:
                    filed.append((cur["sid"], sch["valid_from"], "replaced"))
                cur = sch
        if cur:
            current.append(cur)
    want["unconfirmed"] = want["questions"] = sum(
        f["check_by"] is not None and f["check_by"] <= now for f in current
    )
    old = [h for h in made["history"] + filed if h[1] < now.replace(year=now.year - 1)]
    want["folded"] = len(old)
    lines = {(sid, ended.astimezone(CHICAGO).year) for sid, ended, why in old if why != "undone"}
    left = {
        "facts": len(current)
        + sum(f["state"] == "scheduled" and f["valid_from"] > now for f in made["facts"])
        + len(made["claims"]) - want["claims"],
        "fact_history": len(made["history"]) + len(filed) - len(old),
        "fact_years": len(lines),
        "fact_questions": len(made["questions"]) - want["closed_questions"] + want["questions"],
        "fact_changes": len(made["changes"]) - want["changes"] + want["ended"] + want["started"] - want["_same"] + want["_ends"],
        "fact_card_sent": len(made["sent"]) - want["sent"],
    }  # fmt: skip
    return want, left


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("now", [local(2026, 12, 28, 3), local(2027, 12, 28, 3)])
async def test_a_made_up_year(db, seed, now):
    made = await _year(db, random.Random(seed))
    want, left = _expected(made, now)
    assert want["started"] and want["ended"] and want["set_aside"] and want["folded"]
    n = await run(db, now)
    assert {k: getattr(n, k) for k in want if k[0] != "_"} == {
        k: v for k, v in want.items() if k[0] != "_"
    }
    after = await dump(db)
    assert {t: len(after[t]) for t in left} == left
    assert all(len(line) <= 300 for _, _, line in after["fact_years"])

    again = await run(db, now)
    assert await dump(db) == after
    assert (again.card_chars, again.too_long) == (n.card_chars, n.too_long)
    assert not any(v for k, v in vars(again).items() if k not in ("card_chars", "too_long"))
