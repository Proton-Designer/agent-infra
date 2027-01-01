"""NIGHT-3, item 1: a note waits, goes out once, says where it went, and what Ayman changes is remembered."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from hub.auth.deps import AuthContext
from hub.rooms.errors import HubError
from hub.scratch import router
from hub.scratch.router import Lesson, Question, Who
from hub.sorter.session import SorterDown
from hub.teams import pipeline
from tests.scratch.conftest import HIM, answer

NOW = datetime(2026, 12, 31, 9, tzinfo=UTC)
LATER = NOW + timedelta(minutes=3)


async def tasks(pad, state: str = "submitted") -> list[tuple[str, str, str]]:
    rows = await pad.db.fetchall(
        "SELECT t.title, t.assignee_id, m.body FROM tasks t JOIN messages m ON m.id=t.message_id WHERE t.state=? ORDER BY m.seq",
        (state,),
    )
    return [(r["title"], r["assignee_id"], r["body"]) for r in rows]


async def one(pad, now=LATER):
    return (await pad.notes(now))[0]


async def test_a_note_waits_its_time_and_then_becomes_a_card_of_the_teams_lead(pad):
    await pad.add(HIM, "the settings page jumps", NOW)
    await pad.turn(LATER - timedelta(seconds=1))
    assert (await one(pad)).state == "waiting" and not pad.haiku.asked
    await pad.turn(LATER)
    n = await one(pad)
    assert (
        n.state == "sent" and n.routes[0].name == "Build" and n.routes[0].stage == "Not started yet"
    )
    ((title, who, body),) = await tasks(pad)
    assert (title, who) == ("Fix the settings page", "build-lead")
    assert "the settings page jumps" in body and "Haiku chose you" in body
    await pad.turn(LATER + timedelta(minutes=9))
    assert len(await tasks(pad)) == 1


async def test_an_edit_starts_the_time_again_and_the_new_words_go_out(pad):
    note = await pad.add(HIM, "old words", NOW)
    await pad.edit(HIM, note, "new words", NOW + timedelta(minutes=2))
    await pad.turn(LATER)
    assert (await one(pad)).state == "waiting"
    await pad.turn(NOW + timedelta(minutes=5))
    assert pad.haiku.asked[0].note == "new words"
    with pytest.raises(HubError, match="already gone out"):
        await pad.edit(HIM, note, "too late", LATER)


async def test_held_stays_until_it_is_sent_and_a_deleted_one_never_goes(pad):
    held, gone = await pad.add(HIM, "held", NOW), await pad.add(HIM, "gone", NOW)
    await pad.hold(HIM, held, NOW)
    await pad.remove(HIM, gone, NOW)
    for _ in range(3):
        await pad.turn(LATER + timedelta(days=1))
    assert not pad.haiku.asked
    await pad.send_now(HIM, held, LATER)
    await pad.turn(LATER)
    assert [q.note for q in pad.haiku.asked] == ["held"]


async def test_one_note_can_be_several_tasks_for_different_people(pad):
    pad.haiku.says = [
        answer(part="fix the page"),
        answer(title="Call the bank", part="call the bank", to="me"),
        answer(title="Tidy the notes", part="not in the note", to="agent:solo"),
    ]
    await pad.add(HIM, "fix the page and call the bank", NOW)
    await pad.turn(LATER)
    got = await tasks(pad)
    assert {(t, w) for t, w, _ in got} == {
        ("Fix the settings page", "build-lead"), ("Call the bank", "ayman"), ("Tidy the notes", "solo"),
    }  # fmt: skip
    bodies = {t: b for t, _, b in got}
    assert "\n\nfix the page\n" in bodies["Fix the settings page"]
    assert (
        "\n\nfix the page and call the bank\n" in bodies["Tidy the notes"]
    )  # words that are not in it are not taken


@pytest.mark.parametrize(
    "says", [{"sure": False}, {"to": "team:nobody"}, {"to": None, "guesses": ["team:build", "x"]}]
)
async def test_not_sure_or_not_on_the_list_is_a_question_and_makes_nothing(pad, says):
    pad.haiku.says = [answer(**says)]
    await pad.add(HIM, "something", NOW)
    await pad.turn(LATER)
    assert (await one(pad)).state == "ask" and not await tasks(pad)


async def test_an_answer_makes_the_task_and_is_shown_to_haiku_the_next_time(pad):
    pad.haiku.says = [answer(sure=False)]
    await pad.add(HIM, "write a tweet about the launch", NOW)
    await pad.turn(LATER)
    assert await pad.choose(HIM, (await one(pad)).routes[0].id, "agent:solo", LATER) == "solo"
    assert [(w) for _, w, _ in await tasks(pad)] == ["solo"]
    assert (await one(pad)).state == "sent"
    await pad.add(HIM, "another tweet", LATER)
    await pad.turn(LATER + timedelta(minutes=3))
    lesson = pad.haiku.asked[1].lessons[0]
    assert lesson.chosen == "agent:solo" and "tweet" in lesson.about


async def test_moving_a_task_takes_it_from_the_first_one_and_counts_as_a_mistake(pad):
    await pad.add(HIM, "tidy the notes", NOW)
    await pad.turn(LATER)
    assert await pad.score(LATER) == (1, 1)
    route = (await one(pad)).routes[0]
    await pad.choose(HIM, route.id, "agent:solo", LATER)
    assert [w for _, w, _ in await tasks(pad)] == ["solo"]
    assert [w for _, w, _ in await tasks(pad, "canceled")] == ["build-lead"]
    assert await pad.score(LATER) == (0, 1)
    assert "Ayman chose you" in (await tasks(pad))[0][2]


async def test_a_task_that_was_started_is_not_moved(pad):
    await pad.add(HIM, "tidy the notes", NOW)
    await pad.turn(LATER)
    route = (await one(pad)).routes[0]
    async with pad.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='working', claimed_at='x' WHERE message_id=?", (route.task_id,)
        )
    with pytest.raises(HubError, match="has been started"):
        await pad.choose(HIM, route.id, "agent:solo", LATER)
    assert not await pad.lessons()


async def test_take_back_brings_the_note_back_and_only_its_own_part_of_a_bigger_one(pad):
    note = await pad.add(HIM, "tidy the notes", NOW)
    await pad.turn(LATER)
    await pad.take_back(HIM, (await one(pad)).routes[0].id, LATER)
    n = await one(pad)
    assert (n.id, n.state, n.routes) == (note, "held", ()) and not await tasks(pad)
    pad.haiku.says = [
        answer(part="fix it"),
        answer(title="Call the bank", part="call the bank", to="me"),
    ]
    await pad.edit(HIM, note, "fix it, call the bank", LATER)
    await pad.send_now(HIM, note, LATER)
    await pad.turn(LATER)
    bank = next(
        r
        for r in next(x for x in await pad.notes(LATER) if x.id == note).routes
        if r.chosen == "me"
    )
    await pad.take_back(HIM, bank.id, LATER)
    got = {(x.text, x.state) for x in await pad.notes(LATER)}
    assert got == {("fix it, call the bank", "sent"), ("call the bank", "held")}


async def test_when_haiku_is_away_the_note_waits_and_says_why_then_goes(pad):
    pad.haiku.fails = SorterDown("limit")
    await pad.add(HIM, "x y z", NOW)
    await pad.turn(LATER)
    n = await one(pad)
    assert n.state == "waiting" and "plan's limit" in n.said and n.send_at > LATER
    pad.haiku.fails = None
    await pad.turn(n.send_at)
    assert (await one(pad)).state == "sent"


async def test_no_answer_four_times_is_a_question_not_an_endless_wait(pad):
    pad.haiku.fails = SorterDown("crash")
    await pad.add(HIM, "x y z", NOW)
    at = LATER
    for _ in range(4):
        await pad.turn(at)
        at += timedelta(hours=1)
    assert (await one(pad)).state == "ask" and len(pad.haiku.asked) == 4


async def test_a_hub_that_died_while_handing_out_makes_no_second_task(pad):
    await pad.add(HIM, "x y z", NOW)
    await pad.turn(LATER)
    async with (
        pad.db.write() as c
    ):  # as if it had died after the task was made and before it was written down
        await c.execute("UPDATE scratch_routes SET state='new', task_id=NULL")
        await c.execute("UPDATE scratch_notes SET state='routing'")
    await pad.turn(LATER)
    n = await one(pad)
    assert n.state == "sent" and n.routes[0].task_id and len(await tasks(pad)) == 1


async def test_a_hub_that_died_before_an_answer_asks_again(pad):
    await pad.add(HIM, "x y z", NOW)
    async with pad.db.write() as c:
        await c.execute("UPDATE scratch_notes SET state='routing'")
    await pad.turn(LATER)
    assert (await one(pad)).state == "sent"


async def test_a_plain_note_is_kept_and_makes_nothing(pad):
    pad.haiku.says = [answer(kind="note")]
    await pad.add(HIM, "nice sky", NOW)
    await pad.turn(LATER)
    assert (await one(pad)).state == "kept" and not await tasks(pad)


async def test_only_ayman(pad):
    agent = AuthContext("solo", "claude_code", "owner", "permanent", None, HIM.scopes, "t")
    with pytest.raises(HubError, match="only Ayman"):
        await pad.add(agent, "x", NOW)


async def test_a_refused_team_becomes_a_question_with_the_reason(pad):
    async with pad.db.write() as c:
        await c.execute("UPDATE teams SET room_id=NULL")
    await pad.add(HIM, "x y z", NOW)
    await pad.turn(LATER)
    n = await one(pad)
    assert n.state == "ask" and "no room" in n.routes[0].why


async def test_without_a_chosen_account_the_last_of_the_list_is_used(pad):
    assert await pad.account() == "/b"
    async with pad.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('sorter_account','/a','x')"
        )
    assert await pad.account() == "/a"


def test_an_old_lesson_that_fits_is_found_behind_many_newer_ones():
    old = Lesson("Write tweets about the launch", "agent:solo")
    newer = [Lesson(f"Repair engine number {n}", "team:build") for n in range(50)]
    assert router.nearest("a tweet for the new launch", [*newer, old])[0] == old


def test_an_answer_that_is_no_answer_is_one_question():
    q = Question("Buy milk", (Who("me", "You"),))
    for raw in (
        [],
        ["x"],
        [{"title": ""}],
        [{"title": 5, "to": 7, "guesses": "me", "sure": "yes"}],
    ):
        (r,) = router.check(raw, q)
        assert r.to is None and r.part == "Buy milk"
    assert replace(r, title="x").guesses == ()


# ---- what the review found ---------------------------------------------------------------------------
async def states(pad) -> tuple[list[str], list[str]]:
    n = await pad.db.fetchall("SELECT state FROM scratch_notes ORDER BY created_at, id")
    r = await pad.db.fetchall("SELECT state FROM scratch_routes ORDER BY at, id")
    return [x["state"] for x in n], [x["state"] for x in r]


async def first_route(pad) -> str:
    return (await pad.db.fetchone("SELECT id FROM scratch_routes ORDER BY at, id LIMIT 1"))["id"]


async def test_edit_pressed_twice_on_a_question_makes_one_note(pad):
    pad.haiku.says = [answer(to="team:build", sure=False), answer(title="The other part", to="team:build", sure=False)]  # fmt: skip
    await pad.add(HIM, "do both things", NOW)
    await pad.turn(LATER)
    route = await first_route(pad)
    got = await asyncio.gather(*(pad.take_back(HIM, route, LATER) for _ in range(2)), return_exceptions=True)  # fmt: skip
    assert sum(isinstance(g, HubError) for g in got) == 1
    assert len((await states(pad))[0]) == 2  # the old note and one new one


async def boom(*a, **k):
    raise RuntimeError("the database is locked")


async def test_what_broke_while_handing_out_goes_out_at_the_next_turn(pad, monkeypatch):
    await pad.add(HIM, "fix the page", NOW)
    with monkeypatch.context() as m:
        m.setattr(pipeline, "add_task", boom)
        with pytest.raises(RuntimeError):
            await pad.turn(LATER)
    await pad.turn(LATER + timedelta(minutes=1))
    assert await states(pad) == (["sent"], ["sent"])
    assert len(await tasks(pad)) == 1


async def test_what_breaks_every_time_becomes_a_question(pad, monkeypatch):
    await pad.add(HIM, "fix the page", NOW)
    monkeypatch.setattr(pipeline, "add_task", boom)
    with pytest.raises(RuntimeError):
        await pad.turn(LATER)
    for n in range(4):
        await pad.turn(LATER + timedelta(minutes=n + 1))
    assert await states(pad) == (["ask"], ["ask"])


async def test_a_move_that_broke_is_finished_by_the_loop(pad, monkeypatch):
    await pad.add(HIM, "fix the page", NOW)
    await pad.turn(LATER)
    with monkeypatch.context() as m:
        m.setattr(pad, "_give", boom)
        with pytest.raises(RuntimeError):
            await pad.choose(HIM, await first_route(pad), "agent:solo", LATER)
    assert (await states(pad))[1] == ["new"]
    await pad.turn(LATER)
    assert (await states(pad))[1] == ["sent"]
    assert [who for _, who, _ in await tasks(pad)] == ["solo"]


async def test_the_loop_leaves_a_move_alone_that_is_under_way(pad, monkeypatch):
    await pad.add(HIM, "fix the page", NOW)
    await pad.turn(LATER)
    real = pad._give  # noqa: SLF001

    async def slow(route, now):
        await pad.turn(LATER)  # the loop comes by before the task is made
        await real(route, now)

    monkeypatch.setattr(pad, "_give", slow)
    await pad.choose(HIM, await first_route(pad), "agent:solo", LATER)
    assert len(await tasks(pad)) == 1


async def test_a_note_does_not_go_out_while_it_is_being_changed(pad):
    note = await pad.add(HIM, "old words", NOW)
    await pad.editing(HIM, note, True, NOW + timedelta(minutes=2))
    await pad.turn(LATER + timedelta(minutes=20))
    assert not pad.haiku.asked
    await pad.edit(HIM, note, "new words", LATER + timedelta(minutes=20))
    await pad.turn(LATER + timedelta(minutes=23))
    assert [q.note for q in pad.haiku.asked] == ["new words"]


async def test_a_closed_edit_starts_the_time_again_and_a_left_one_goes_out_at_last(pad):
    note = await pad.add(HIM, "words", NOW)
    await pad.editing(HIM, note, True, NOW)
    await pad.editing(HIM, note, False, NOW + timedelta(minutes=5))
    await pad.turn(NOW + timedelta(minutes=8))
    assert len(pad.haiku.asked) == 1
    left = await pad.add(HIM, "left", NOW)
    await pad.editing(HIM, left, True, NOW)
    await pad.turn(NOW + timedelta(minutes=30))
    assert len(pad.haiku.asked) == 2


# ---- WIDGET-ACCESS: a connector's note is not Ayman's word. The one point that must not be wrong ------------------------
APP = AuthContext(
    "oauth-app", "claude_app", "public", "permanent", None, frozenset({"hub:owner_view"}), "t"
)


async def test_a_connectors_note_is_never_sorted_or_handed_out_by_itself(pad):
    note = await pad.add_from(APP, "delete the old photos", NOW)
    assert (await one(pad)).state == "held" and (await one(pad)).source
    for days in range(0, 40, 3):  # whatever the time, and with the loop's own recovery each turn
        await pad.turn(LATER + timedelta(days=days))
    assert not pad.haiku.asked and await tasks(pad) == []
    # the edit box opened and closed, or the words changed: it still waits for his Send
    await pad.editing(HIM, note, True, NOW)
    await pad.editing(HIM, note, False, NOW)
    await pad.edit(HIM, note, "delete the old photos of May", NOW)
    await pad.turn(LATER + timedelta(days=50))
    assert not pad.haiku.asked and (await one(pad)).state == "held"


async def test_the_connector_has_no_way_to_send_it(pad):
    note = await pad.add_from(APP, "an idea", NOW)
    for press in (
        pad.send_now(APP, note, NOW),
        pad.edit(APP, note, "x", NOW),
        pad.remove(APP, note, NOW),
    ):
        with pytest.raises(HubError, match="only Ayman"):
            await press


async def test_when_he_sends_it_the_card_says_the_words_are_not_his(pad):
    note = await pad.add_from(APP, "the settings page jumps", NOW)
    await pad.send_now(HIM, note, LATER)
    await pad.turn(LATER)
    ((_, _, body),) = await tasks(pad)
    details = body.split("\n\n")[1]  # the card is its title, then its details
    assert details.startswith("Written by ") and "not by Ayman, who then pressed Send" in details
    assert "in Ayman's own words" not in body


async def test_connectors_cannot_fill_the_pad(pad):
    for i in range(20):
        await pad.add_from(APP, f"idea {i}", NOW)
    with pytest.raises(HubError, match="enough notes"):
        await pad.add_from(APP, "one more", NOW)
    await pad.add(HIM, "his own still fits", NOW)
