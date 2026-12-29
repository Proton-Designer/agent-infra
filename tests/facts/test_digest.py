"""The digest: its order and limits, how a question is worded and rests, and when a slot is due."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.facts import digest
from tests.facts.rows import (
    CHICAGO,
    at,
    cell,
    fact,
    insert,
    local,
    migrated,
    question,
    subject,
)

NOW = local(2026, 12, 28, 8)
SAID = local(2026, 12, 27, 15)


@pytest.fixture
async def db(tmp_path):
    async with migrated(tmp_path) as d:
        yield d


async def build(db, now=NOW, **kw):
    d = await digest.build(db, now, CHICAGO, **kw)
    assert d is not None
    return d


async def silent(db, now=NOW):
    return await digest.build(db, now, CHICAGO) is None


async def change(db, sid, after, attribute="status", when=SAID, before=None, **kw):
    def row(value):
        return value and json.dumps(
            {"value": value, "source": "owner", "said_by": "ayman", "said_at": "2026-12-27T21:00:00.000Z", **kw}
        )  # fmt: skip

    cid = f"{await cell(db, 'SELECT COUNT(*) FROM fact_changes'):020d}ABCDEF"
    return await insert(
        db, "fact_changes", id=cid, subject_id=sid, attribute=attribute, before=row(before), after=row(after), at=when
    )  # fmt: skip


async def due_facts(db, n):
    """n facts past their check date, each with its open question, oldest first."""
    out = []
    for i in range(n):
        sid = await subject(db, f"Venture {i:03d}")
        old = at(2026, 6, 1) + timedelta(minutes=i)
        fid = await fact(db, sid, "live", old, check_by=old + timedelta(days=90))
        out.append(
            await question(db, f"check:{sid}:status", at(2026, 9, 1) + timedelta(minutes=i),
                           why="check", subject_id=sid, fact_id=fid)
        )  # fmt: skip
    return out


async def test_nothing_to_say_is_none(db):
    assert await silent(db)


async def test_the_order_and_the_words(db):
    kite = await subject(db, "Blue Kite")
    changed = await change(db, kite, "ended")
    asked = (await due_facts(db, 1))[0]
    d = await build(db, items=["Call with Sam at 15:00 moved to 17:00"], down=["scout"])
    assert d.text.split("\n") == [
        "Call with Sam at 15:00 moved to 17:00",
        f"Question {asked[-6:]}: Is Venture 000 still live?",
        "Saved: Blue Kite is ended (you said so on 27 Dec). Undo: ABCDEF",
        "Not answering: scout",
    ]
    assert (d.question_ids, d.change_ids) == ((asked,), (changed,))


async def test_who_said_a_saved_fact_and_what_is_no_longer_current(db):
    cafe = await subject(db, "Harbor Cafe")
    await change(db, cafe, "1,850", "monthly_rent", source="signed", said_by="lead")
    await change(db, "ayman", "Springfield", "home", source="relay", said_by="lead")
    await change(db, "ayman", None, "location", before="Denver")
    text = (await build(db)).text.split("\n")
    assert text == [
        "Saved: Harbor Cafe's monthly rent is 1,850 (from lead, 27 Dec). Undo: ABCDEF",
        "Saved: your home is Springfield (lead says you said so on 27 Dec). Undo: ABCDEF",
        "No longer current: your location is Denver. Undo: ABCDEF",
    ]


async def test_every_kind_of_question_is_one_line_a_short_word_answers(db):
    kite = await subject(db, "Blue Kite")
    fid = await fact(db, kite, "live", SAID)

    async def ask(why, statement, **kw):
        qid = await question(db, f"t{why}{statement}", SAID, why=why, statement=json.dumps(statement), **kw)  # fmt: skip
        d = await build(db)
        async with db.write() as c:
            await c.execute("UPDATE fact_questions SET closed_at=? WHERE id=?", ("2026", qid))
        assert "\n" not in d.text and d.question_ids == (qid,)
        return d.text.split(": ", 1)[1]

    assert await ask("name", {"subject": "HK"}) == 'Who or what is "HK"?'
    near = {"subject": "Blu Kite\nx", "near": ["Blue Kite", "Red Kite"]}
    assert await ask("name", near) == 'Who or what is "Blu Kite x": Blue Kite, Red Kite or something new?'  # fmt: skip
    clash = {"value": "ended", "attribute": "status"}
    assert await ask("clash", clash, subject_id=kite, fact_id=fid) == "Is Blue Kite now ended, not live?"  # fmt: skip
    assert await ask("clash", clash, subject_id=kite) == "Is Blue Kite now ended, not live?"
    rent = {"value": "900", "attribute": "rent"}  # nothing current to be compared with
    assert await ask("clash", rent, subject_id=kite) == "Is Blue Kite's rent now 900?"
    until = {**clash, "valid_from": "2026-12-30T06:00:00.000Z", "valid_to": "2027-01-06T06:00:00.000Z"}  # fmt: skip
    assert await ask("sensitive", until, subject_id=kite) == (
        "Is it right that Blue Kite is ended from 30 Dec 2026 until 5 Jan 2027?"
    )
    trip = {"value": "Denver", "attribute": "location"}
    assert await ask("end_date", trip, subject_id="ayman") == "Until which day is your location Denver?"  # fmt: skip
    speaker = {"value": "ended", "attribute": "status", "said_by": "scout"}
    assert await ask("speaker", speaker, subject_id=kite) == "scout says you said that Blue Kite is ended. Did you?"  # fmt: skip
    assert await ask("sensitive", clash, subject_id=kite) == "Is it right that Blue Kite is ended?"
    assert await ask("sensitive", [], subject_id=kite)  # an unreadable statement still asks


async def test_fifteen_lines_fit_and_sixteen_say_how_many_more(db):
    kite = await subject(db, "Blue Kite")
    changes = [await change(db, kite, "live") for _ in range(12)]
    questions = await due_facts(db, 3)
    d = await build(db)
    assert len(d.text.split("\n")) == 15 and "more" not in d.text
    assert d.change_ids == tuple(changes) and d.question_ids == tuple(questions)

    d = await build(db, items=[f"i{n}" for n in range(20)])
    assert d.text.split("\n")[-1] == "... and 21 more" and d.question_ids == ()

    d = await build(db, items=["one"])
    lines = d.text.split("\n")
    assert len(lines) == 15 and lines[-1] == "... and 2 more"
    # what was not shown is not marked: the next digest has it
    assert d.change_ids == tuple(changes[:10])
    await digest.mark_shown(db, d, NOW)
    assert (await build(db, NOW + timedelta(hours=10))).change_ids == tuple(changes[10:])


async def test_a_hundred_due_facts_are_three_questions_at_a_time_and_none_starves(db):
    ids = await due_facts(db, 100)
    seen, now = [], NOW
    for _ in range(34):  # 17 days of two digests
        d = await build(db, now)
        assert len(d.question_ids) == 3 and d.text.count("Question") == 3
        await digest.mark_shown(db, d, now)
        seen += d.question_ids
        now += timedelta(hours=12)
    assert seen[:84] == ids[:84]  # oldest first
    assert set(seen) == set(ids)


async def test_a_question_rests_fourteen_days_to_the_second(db):
    (qid,) = await due_facts(db, 1)
    await digest.mark_shown(db, await build(db), NOW)
    for table in ("facts", "fact_questions"):
        assert await cell(db, f"SELECT asked_at FROM {table}") == "2026-12-28T14:00:00.000Z"
    assert await silent(db, NOW + timedelta(days=14, seconds=-1))
    assert (await build(db, NOW + timedelta(days=14))).question_ids == (qid,)
    assert (await build(db, NOW + timedelta(days=14, seconds=1))).question_ids == (qid,)


async def test_the_same_question_under_a_new_id_rests_too(db):
    await question(db, "name:hk", SAID, asked_at=SAID, closed_at=SAID, answer="no")
    await question(db, "name:hk", NOW)
    assert await silent(db)
    # a new check question about a fact that was asked about last week
    sid = await subject(db, "Blue Kite")
    fid = await fact(db, sid, "live", at(2026, 6, 1), check_by=at(2026, 9, 1), asked_at=SAID)
    await question(db, "check:x", NOW, why="check", fact_id=fid)
    assert await silent(db)


async def test_a_check_is_not_asked_once_the_fact_was_confirmed_or_ended(db):
    await due_facts(db, 1)
    async with db.write() as c:
        await c.execute("UPDATE facts SET check_by='2027-03-01T00:00:00.000Z'")
    assert await silent(db)
    async with db.write() as c:
        await c.execute("UPDATE facts SET check_by='2026-09-01T00:00:00.000Z', valid_to='2026-12-01T00:00:00.000Z'")  # fmt: skip
    assert await silent(db)


async def test_undone_and_already_shown_changes_are_not_told(db):
    kite = await subject(db, "Blue Kite")
    await change(db, kite, "ended")
    await digest.mark_shown(db, await build(db), NOW)
    assert await silent(db)
    cid = await change(db, kite, "live")
    async with db.write() as c:
        await c.execute("UPDATE fact_changes SET undone_at='2026' WHERE id=?", (cid,))
    assert await silent(db)


# ---- when
def test_a_slot_is_due_from_its_minute_until_two_hours_later():
    day = lambda *t: local(2026, 12, 28, *t)  # noqa: E731
    assert digest.due(None, day(7, 59, 59), CHICAGO) is None
    assert digest.due(None, day(8), CHICAGO) == day(8)
    assert digest.due(None, day(10), CHICAGO) == day(8)  # the hub was off at 8:00
    assert digest.due(None, day(10, 0, 1), CHICAGO) is None  # off for too long: skipped
    assert digest.due(None, day(18), CHICAGO) == day(18)
    assert digest.due(None, day(20, 0, 1), CHICAGO) is None


def test_the_same_slot_is_never_sent_twice():
    day = lambda *t: local(2026, 12, 28, *t)  # noqa: E731
    for last in (day(8), day(8, 0, 30), day(9, 59)):  # its slot, or the moment it went out
        assert digest.due(last, day(9, 59, 30), CHICAGO) is None
        assert digest.due(last, day(18, 5), CHICAGO) == day(18)
    assert digest.due(local(2026, 12, 27, 18), day(8), CHICAGO) == day(8)


@pytest.mark.parametrize(
    ("days", "slots"),
    [
        # clocks forward on 8 March 2026, back on 1 November 2026
        ((2026, 3, 7), [(7, 14), (8, 0), (8, 13), (8, 23), (9, 13), (9, 23)]),
        ((2026, 10, 31), [(31, 13), (31, 23), (1, 14), (2, 0), (2, 14), (3, 0)]),
    ],
)
def test_the_wall_clock_stays_on_the_days_the_clocks_change(days, slots):
    now, last, sent = local(*days), None, []
    end = now + timedelta(days=3)
    while now < end:
        slot = digest.due(last, now, CHICAGO)
        if slot:
            assert slot.tzinfo is UTC and slot.astimezone(CHICAGO).hour in (8, 18)
            sent.append(slot)
            last = now
        now += timedelta(minutes=1)
    assert [(s.day, s.hour) for s in sent] == slots
    assert all(isinstance(s, datetime) and s.minute == 0 for s in sent)
