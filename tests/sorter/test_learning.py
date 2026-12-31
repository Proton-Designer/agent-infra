"""What the sorter learns: which corrections a session is shown, a sender's history, a move that teaches and its undo, rules."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from hub.db.util import new_id
from hub.domains import service as domains
from hub.rooms.errors import HubError
from hub.sorter import learning, prompt, trial
from hub.sorter.likeness import words
from hub.sorter.ports import Batch, Conversation
from tests.sorter.conftest import MIN, House, answer
from tests.sorter.test_service import AGENT, HIM

DANA = "Dana <dana@bluekite.example>"


def day(n: int) -> str:
    return f"2027-01-{n:02d}T00:00:00.000Z"


async def put(house: House, table: str, **row: Any) -> str:
    row = {"id": new_id()} | row
    async with house.db.write() as c:
        await c.execute(
            f"INSERT INTO {table}({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",  # noqa: S608
            tuple(row.values()),
        )
    return row["id"]


async def result(house: House, **over: Any) -> str:
    row = {
        "batch_id": "b", "source_id": "mail", "thread_id": new_id(), "outside_ids": "[]", "verdict": "task",
        "domain_id": "yuen", "summary": "Asks for the figures", "why": "", "sure": 1, "sender": DANA,
        "landed": 1, "at": day(1), "sorted_at": day(1),
    }  # fmt: skip
    return await put(house, "sort_results", **(row | over))


def test_words_ignores_small_words_and_plurals():
    assert words("The invoices of Mr. Lee and the invoice") == words("invoice LEE")


async def test_an_old_correction_that_fits_beats_newer_ones(house: House):
    await put(house, "sort_examples", result_id="r", source_id="other", about="Quarterly figures for the audit", domain_id="work", at=day(1))  # fmt: skip
    for n in range(2, 28):
        await put(house, "sort_examples", result_id="r", source_id="mail", about=f"A parcel, number {n}", at=day(n))  # fmt: skip
    await house.arrive("m1", text="Could you send the quarterly figures for the audit?")
    await house.turn(6 * MIN)
    shown = house.sorter.batches[0].corrections
    assert len(shown) == 20
    assert shown[0]["about"] == "Quarterly figures for the audit"
    assert shown[1]["about"] == "A parcel, number 27"  # of equal ones the newest


async def test_the_same_sender_counts_without_a_shared_word(house: House):
    mine = await result(house)
    await put(house, "sort_examples", result_id=mine, source_id="mail", about="Nothing alike", domain_id="work", at=day(1))  # fmt: skip
    await put(house, "sort_examples", result_id="r", source_id="mail", about="A newer one", at=day(9))  # fmt: skip
    await house.arrive("m1")
    await house.turn(6 * MIN)
    assert house.sorter.batches[0].corrections[0]["about"] == "Nothing alike"


async def test_where_a_sender_went_counts_what_he_said(house: House):
    await result(house)
    await result(house, mark="right")
    moved = await result(house, mark="wrong")
    await put(house, "sort_examples", result_id=moved, source_id="mail", about="x", domain_id="school", at=day(2))  # fmt: skip
    noise = await result(house, mark="wrong")
    await put(house, "sort_examples", result_id=noise, source_id="mail", about="x", verdict="skip", at=day(2))  # fmt: skip
    await result(house, mark="wrong")  # just wrong: it says nothing about where
    await result(house, sender="Someone else")
    await result(house, source_id="other")
    got = await learning.of_sender(house.db, "mail", DANA)
    assert sorted((g["verdict"], g["domain_id"], g["times"], g["confirmed"]) for g in got if g["domain_id"]) == [
        ("task", "school", 1, 1),
        ("task", "yuen", 2, 1),
    ]  # fmt: skip
    assert [(g["verdict"], g["times"], g["confirmed"]) for g in got if not g["domain_id"]] == [
        ("skip", 1, 1)
    ]
    assert await learning.of_sender(house.db, "mail", "") == ()
    await house.arrive("m1")
    await house.turn(6 * MIN)
    [conv] = house.sorter.batches[0].conversations
    assert conv.sender_before == got


async def test_not_worth_showing_is_learned_and_taken_back(house: House):
    r = await result(house)
    for _ in range(2):
        await trial.mark(house.db, HIM, r, False, house.now, skip=True)
    [x] = await house.rows("SELECT * FROM sort_examples WHERE active=1")
    assert (x["verdict"], x["domain_id"]) == ("skip", None)
    await house.arrive("m1", text="the figures")
    await house.turn(6 * MIN)
    assert house.sorter.batches[0].corrections[0]["verdict"] == "skip"
    await trial.mark(house.db, HIM, r, None, house.now)
    assert await house.rows("SELECT * FROM sort_examples WHERE active=1") == []


async def test_bringing_back_teaches_never_to_skip(house: House):
    house.sorter.say = lambda b: [
        answer(c.key, verdict="skip", domain_id=None, new_project=None) for c in b.conversations
    ]
    await house.arrive("m1")
    await house.turn(6 * MIN)
    [r] = await house.results()
    await house.sorting.bring_back(HIM, r["id"], house.now)
    [x] = await learning.learned(house.db)
    assert (x.verdict, x.about) == ("keep", r["summary"])


# ---- a move teaches ---------------------------------------------------------------------------------
@pytest.fixture
def tree(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(c: Any) -> list[Any]:
        return [SimpleNamespace(id=i, path=i.title()) for i in ("yuen", "school", "work")]

    monkeypatch.setattr(domains, "tree", fake)


async def project(house: House, domain: str | None, found_by: str = "sorter") -> None:
    async with house.db.write() as c:
        await c.execute("DELETE FROM project_info WHERE goal_id='p'")
        await c.execute(
            "INSERT OR IGNORE INTO goals(id, title, why, status, brain_refs, created_at, updated_at, definition_of_done)"
            " VALUES ('p','P','','active','[]','','','')"
        )
        await c.execute(
            "INSERT OR IGNORE INTO domains(id, name, description, position, created_at, updated_at)"
            " VALUES (?1, ?1, '', 0, '', '')",
            (domain,),
        )
        await c.execute(
            "INSERT INTO project_info(goal_id, domain_id, found_by, updated_at) VALUES ('p',?,?,'')",
            (domain, found_by),
        )


async def active(house: House) -> list[tuple[str, str | None]]:
    rows = await house.rows("SELECT * FROM sort_examples WHERE active=1 ORDER BY result_id")
    return [(r["result_id"], r["domain_id"]) for r in rows]


async def test_a_move_teaches_every_message_of_it_and_undo_takes_it_back(house: House, tree: None):
    a = await result(house, id="a", project_id="p")
    b = await result(house, id="b", project_id="p", sender="Lee")
    await result(house, id="c", project_id="p", landed=0)  # the trial: nothing was made of it
    await project(house, "school")
    for _ in range(2):  # twice says it once
        assert await learning.follow(house.db, HIM, "p", "yuen", house.now) == "School"
    assert await active(house) == [(a, "school"), (b, "school")]
    assert len(await house.rows("SELECT * FROM sort_examples")) == 2
    assert {r["id"]: r["mark"] for r in await house.results()} == {"a": "wrong", "b": "wrong", "c": None}  # fmt: skip
    await project(house, "work")
    assert await learning.follow(house.db, HIM, "p", "school", house.now) == "Work"
    assert await active(house) == [(a, "work"), (b, "work")]
    await project(house, "yuen")
    assert await learning.follow(house.db, HIM, "p", "work", house.now) == ""
    assert await active(house) == []
    assert {r["mark"] for r in await house.results()} == {None}


async def test_an_undo_of_something_else_leaves_his_correction(house: House, tree: None):
    await result(house, id="a", project_id="p")
    await project(house, "yuen")
    await trial.mark(house.db, HIM, "a", False, house.now, domain_id="school")
    assert (
        await learning.follow(house.db, HIM, "p", "yuen", house.now) == ""
    )  # its domain is what it was
    assert await active(house) == [("a", "school")]
    assert [r["mark"] for r in await house.results()] == ["wrong"]


async def test_moved_away_and_back_what_he_had_said_counts_again(house: House, tree: None):
    await result(house, id="a", project_id="p", mark="wrong")
    async with house.db.write() as c:
        async with c.execute("SELECT * FROM sort_results WHERE id='a'") as cur:
            await learning.keep(c, await cur.fetchone(), house.now)
    await result(house, id="b", project_id="p", mark="right")
    await result(house, id="d", project_id="p")
    await trial.mark(house.db, HIM, "d", False, house.now, domain_id="work")
    was = "yuen"
    for domain in ("school", "work", "yuen"):
        await project(house, domain)
        await learning.follow(house.db, HIM, "p", was, house.now)
        was = domain
    left = await house.rows("SELECT * FROM sort_examples WHERE active=1 ORDER BY result_id")
    assert [(r["result_id"], r["domain_id"], r["verdict"]) for r in left] == [("a", "yuen", "keep"), ("d", "work", None)]  # fmt: skip
    assert {r["id"]: r["mark"] for r in await house.results()} == {"a": "wrong", "b": "right", "d": "wrong"}  # fmt: skip


async def test_what_he_confirms_after_a_move_stays_when_it_is_moved_back(house: House, tree: None):
    await result(house, id="a", project_id="p")
    await project(house, "school")
    await learning.follow(house.db, HIM, "p", "yuen", house.now)
    await trial.mark(house.db, HIM, "a", False, house.now, domain_id="school")
    await project(house, "yuen")
    await learning.follow(house.db, HIM, "p", "school", house.now)
    assert await active(house) == [("a", "school")]


async def test_what_teaches_nothing(house: House, tree: None):
    await result(house, id="a", project_id="p", mark="right")
    await project(house, "school", found_by="ayman")
    assert await learning.follow(house.db, HIM, "p", "yuen", house.now) == ""  # one he made himself
    await project(house, "gone")
    assert await learning.follow(house.db, HIM, "p", "yuen", house.now) == ""
    assert await learning.follow(house.db, HIM, "nothing", None, house.now) == ""
    assert await active(house) == []
    assert [r["mark"] for r in await house.results()] == ["right"]  # his mark stands
    with pytest.raises(HubError):
        await learning.follow(house.db, AGENT, "p", "yuen", house.now)


async def test_an_unclear_one_he_placed_teaches_even_the_guessed_domain(house: House, tree: None):
    await result(house, id="a", project_id="p", verdict="unclear", domain_id="yuen")
    await project(house, "yuen")
    assert await learning.follow(house.db, HIM, "p", None, house.now) == "Yuen"
    assert await active(house) == [("a", "yuen")]


# ---- his side ---------------------------------------------------------------------------------------
async def test_forget(house: House):
    await put(house, "sort_examples", id="e1", result_id="r", source_id="mail", about="x", at=day(1))  # fmt: skip
    with pytest.raises(HubError):
        await learning.forget(house.db, AGENT, "e1")
    await learning.forget(house.db, HIM, "e1")
    assert await learning.learned(house.db) == []
    with pytest.raises(HubError):
        await learning.forget(house.db, HIM, "e1")


async def test_his_rules_reach_the_session_outside_the_markers(house: House):
    with pytest.raises(HubError):
        await learning.set_rules(house.db, AGENT, "x", house.now)
    with pytest.raises(HubError):
        await learning.set_rules(house.db, HIM, "x" * (learning.RULES_MAX + 1), house.now)
    await learning.set_rules(house.db, HIM, " Flights go to School.\r\nNever skip Dana. ", house.now)  # fmt: skip
    await house.arrive("m1")
    await house.turn(6 * MIN)
    batch = house.sorter.batches[0]
    assert batch.rules == "Flights go to School.\nNever skip Dana."
    text = prompt.render(batch, "MARK")
    assert "Never skip Dana." in text.split("MARK")[1]  # before the first marker line


def test_the_prompt_says_a_verdict_only_where_there_is_one():
    b = Batch(
        conversations=(Conversation(key="c1", messages=()),),
        corrections=({"about": "a", "domain_id": "d"}, {"about": "b", "verdict": "skip"}),
    )
    known = prompt.render(b, "MARK").split("MARK")[1]
    assert '{"n":1,"domain_id":"d","project_id":null}' in known
    assert '{"n":2,"domain_id":null,"project_id":null,"verdict":"skip"}' in known


async def test_the_weeks(house: House):
    at = datetime(2027, 1, 13, 18, tzinfo=UTC)  # a Wednesday
    await result(house, mark="right", sorted_at="2027-01-12T12:00:00.000Z")
    await result(
        house, mark="wrong", sorted_at="2027-01-11T06:30:00.000Z"
    )  # Monday, 00:30 in Chicago
    await result(house, mark="right", sorted_at="2027-01-11T05:30:00.000Z")  # still Sunday there
    await result(house, sorted_at="2027-01-12T12:00:00.000Z")  # not marked
    got = await learning.weeks(house.db, at, "America/Chicago")
    assert [(w.monday, w.marked, w.right) for w in got] == [("2027-01-11", 2, 1), ("2027-01-04", 1, 1)]  # fmt: skip
