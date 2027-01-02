"""What comes back in review opens a card (hub/machines/lessons.py): one kind on two cards, one card, on Mondays."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hub.console import timefmt
from hub.machines import incidents, lessons
from hub.teams import reviews
from hub_teams.assets import hub_card
from tests.teams.conftest import hub, make_team  # noqa: F401  (the fixture)

# a Monday, 12:00 UTC: 06:00 or later in the owner's zone or east of it
MONDAY = datetime(2027, 3, 8, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
SHA = "a" * 40


def sent(kind: str, card: str, ago: timedelta = DAY) -> tuple[str, str, str, datetime]:
    return (kind, card, SHA, MONDAY - ago)


def keys(rows, after=None) -> list[str]:
    return [w.key for w in lessons.wanted(rows, after or {}, MONDAY)]


def test_the_tool_and_the_hub_know_the_same_kinds():
    assert hub_card.KINDS == reviews.KINDS and set(reviews.KINDS) == set(lessons.KINDS)
    assert reviews.NOT_NAMED not in lessons.KINDS


def test_two_cards_make_one_and_one_card_twice_makes_none():
    assert keys([sent("alarm-repeats", "c1"), sent("alarm-repeats", "c1")]) == []
    assert keys([sent("alarm-repeats", "c1"), sent("alarm-repeats", "c2")]) == [
        "lesson:alarm-repeats"
    ]
    assert keys([sent("alarm-repeats", "c1"), sent("alarm-repeats", "c2", 15 * DAY)]) == []


def test_other_and_an_unknown_word_never_open_one():
    assert keys([sent(k, c) for k in ("other", "made-up") for c in ("c1", "c2", "c3")]) == []


def test_after_its_card_was_closed_only_newer_send_backs_count():
    two = [sent("no-limit", "c1", 3 * DAY), sent("no-limit", "c2", 2 * DAY)]
    assert keys(two, {"lesson:no-limit": MONDAY - DAY}) == []
    assert keys(two, {"lesson:no-limit": MONDAY - 4 * DAY}) == ["lesson:no-limit"]


def test_the_card_names_the_command_that_closes_it():
    (want,) = lessons.wanted([sent("says-done", "c1"), sent("says-done", "c2")], {}, MONDAY)
    assert "scripts/lesson_check.py" in want.body and f"--bad {SHA[:12]}" in want.body
    assert len(want.title) <= 60


@pytest.fixture
async def world(hub, monkeypatch, tmp_path):  # noqa: F811
    # what repeats reads the run folder of the machine: on the machine the hub lives on it would read its real faults
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path))
    await make_team(hub, "agent-hub", "Agent Hub")
    state = hub.app.state

    live_state = state

    class World:
        db = hub.db
        state = live_state

        async def what_repeats(self, at: datetime) -> None:
            await incidents.look(hub.db, state, at)

        def switch(self, value: str) -> None:
            monkeypatch.setattr(state.settings, "lesson_cards", value)

        async def back(self, kind: str, card: str, at: datetime, team: str = "agent-hub") -> None:
            detail: dict[str, Any] = {"verdict": "CHANGES", "sha": SHA, "kind": kind, "ok": True}
            async with hub.db.write() as c:
                await c.execute(  # the card of the team that was reviewed
                    "INSERT OR IGNORE INTO messages(id, room_id, sender_id, kind, body, created_at) SELECT ?, id, 'system', 'task', 'b', ? FROM rooms LIMIT 1",
                    (card, at.isoformat()),
                )
                await c.execute(
                    "INSERT OR IGNORE INTO tasks(message_id, state, updated_at, team_id, title) VALUES (?,'working',?,?,'t')",
                    (card, at.isoformat(), team),
                )
                await c.execute(
                    "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
                    (f"{kind}-{card}-{at.isoformat()}", at.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "rev", "task.review.verdict", card, json.dumps(detail)),
                )  # fmt: skip

        async def look(self, later: timedelta = timedelta(0)) -> None:
            await lessons.look(hub.db, state, MONDAY + later)

        async def cards(self) -> list[tuple[str, str, str]]:
            rows = await hub.db.fetchall("SELECT title, assignee_id, message_id FROM tasks WHERE title LIKE 'Comes back in review:%' ORDER BY rowid")  # fmt: skip
            return [(r["title"], r["assignee_id"], r["message_id"]) for r in rows]

        async def would(self) -> list[str]:
            return await incidents.would_open(hub.db)

    return World()


async def planted(world, kind: str = "alarm-repeats") -> None:
    await world.back(kind, "c1", MONDAY - 2 * DAY)
    await world.back(kind, "c2", MONDAY - DAY)


async def test_in_practice_it_says_and_what_repeats_does_not_take_it_off(world):
    await planted(world)
    await world.look()
    assert await world.cards() == []
    assert await world.would() == ["Comes back in review: an alarm that repeats"]
    await world.what_repeats(MONDAY + DAY)
    assert await world.would() == ["Comes back in review: an alarm that repeats"]


async def test_the_next_monday_gives_the_lead_one_card_and_never_a_double(world):
    world.switch("on")
    await world.back("alarm-repeats", "c1", MONDAY - DAY)
    await world.look()
    assert await world.cards() == []  # one card alone
    await world.back("alarm-repeats", "c2", MONDAY + DAY)
    await world.look(2 * DAY)  # this week was looked at: it waits
    assert await world.cards() == []
    await world.look(7 * DAY)
    await world.look(7 * DAY)
    await world.look(8 * DAY)
    ((title, assignee, _),) = await world.cards()
    assert (title, assignee) == ("Comes back in review: an alarm that repeats", "agent-hub-lead-1")


async def test_closed_and_back_again_gives_a_new_card_that_names_the_old_one(world):
    world.switch("on")
    await planted(world)
    await world.look()
    ((_, _, first),) = await world.cards()
    async with world.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed', updated_at=? WHERE message_id=?", ((MONDAY + 8 * DAY).isoformat(), first))  # fmt: skip
    await world.look(7 * DAY)
    assert len(await world.cards()) == 1  # nothing sent back since it was closed
    await world.back("alarm-repeats", "c3", MONDAY + 9 * DAY)
    await world.back("alarm-repeats", "c4", MONDAY + 10 * DAY)
    await world.look(14 * DAY)
    cards = await world.cards()
    assert len(cards) == 2
    body = await world.db.fetchone("SELECT body FROM messages WHERE id=?", (cards[1][2],))
    assert f"The card before this one: {first}" in body["body"]


async def test_at_most_three_a_week(world):
    world.switch("on")
    for kind in [k for k in lessons.KINDS if k != "other"]:
        await planted(world, kind)
    await world.look()
    assert len(await world.cards()) == 3


async def test_monday_before_six_waits(world, monkeypatch):
    monkeypatch.setattr(timefmt, "zone_name", lambda: "UTC")
    await planted(world)
    await world.look(-timedelta(hours=7))  # Monday 05:00
    assert await world.would() == []
    await world.look(-timedelta(hours=6))
    assert await world.would() == ["Comes back in review: an alarm that repeats"]


async def test_closed_in_the_middle_of_a_week_what_came_back_after_it_counts(world):
    world.switch("on")
    await planted(world)
    await world.look()
    ((_, _, first),) = await world.cards()
    async with world.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed', updated_at=? WHERE message_id=?", ((MONDAY + 2 * DAY).isoformat(), first))  # fmt: skip
    await world.back("alarm-repeats", "c3", MONDAY + 3 * DAY)
    await world.back("alarm-repeats", "c4", MONDAY + 4 * DAY)
    await world.look(7 * DAY)
    assert len(await world.cards()) == 2


async def test_a_card_that_could_not_be_made_does_not_make_a_fourth(world, monkeypatch):
    world.switch("on")
    for kind in [k for k in lessons.KINDS if k != "other"]:
        await planted(world, kind)
    opened, n = incidents._open, 0

    async def the_second_fails(*args):
        nonlocal n
        n += 1
        return None if n == 2 else await opened(*args)

    monkeypatch.setattr(incidents, "_open", the_second_fails)
    await world.look()
    assert len(await world.cards()) == 2
    await world.look(timedelta(minutes=5))
    await world.look(timedelta(minutes=10))
    assert len(await world.cards()) == 3


async def test_only_the_teams_that_are_named_count(world, hub):  # noqa: F811
    await make_team(hub, "other-team", "Other")
    await world.back("alarm-repeats", "c1", MONDAY - 2 * DAY)
    await world.back("alarm-repeats", "c2", MONDAY - DAY, team="other-team")
    await world.look()
    assert await world.would() == []


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_card_whose_making_was_not_remembered_is_not_made_again(world, monkeypatch, restarted):  # noqa: F811  # fmt: skip
    world.switch("on")
    await planted(world)
    keep, n = incidents._keep, 0

    async def fails_once(*args):
        nonlocal n
        n += 1
        if n == 1:
            raise RuntimeError("database is locked")
        await keep(*args)

    monkeypatch.setattr(incidents, "_keep", fails_once)
    with pytest.raises(RuntimeError):
        await world.look()
    if restarted:  # what the process held in memory is gone
        vars(world.state).get("_state", {}).pop("incident_failed", None)
    await world.look(timedelta(minutes=5))
    await world.look(7 * DAY)
    assert len(await world.cards()) == 1


async def test_a_card_nothing_remembers_still_counts_for_the_three_a_week(world, monkeypatch):
    world.switch("on")
    for kind in [k for k in lessons.KINDS if k != "other"]:
        await planted(world, kind)
    keep, n = incidents._keep, 0

    async def fails_once(*args):
        nonlocal n
        n += 1
        if n == 2:
            raise RuntimeError("database is locked")
        await keep(*args)

    monkeypatch.setattr(incidents, "_keep", fails_once)
    with pytest.raises(RuntimeError):
        await world.look()
    await world.look(timedelta(minutes=5))
    assert len(await world.cards()) == 3
