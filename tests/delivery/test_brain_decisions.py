"""Item 15, piece 2: a finished card's decisions are handed to the librarian until it says what it did with them."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.brain import decisions, gaps
from hub.delivery import librarian
from hub.messages import system_posts
from hub.rooms.errors import HubError
from tests.auth.conftest import hub  # noqa: F401

NOW = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
NOTE_ID = "1aBcDeFgHiJkLmNoPqRsTuVwX"


def who(agent: str) -> AuthContext:
    return AuthContext(agent, "claude_code", "local", "permanent", None, sc.ALL_SCOPES, "t")


@pytest.fixture
async def on(hub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(decisions, "TEAMS", ("crew",))
    await hub.make("maker")
    async with hub.db.write() as c:
        await system_posts._ensure_dm(c, "system", "ayman")  # noqa: SLF001
        await c.execute(
            "INSERT OR IGNORE INTO rooms(id, kind, name, created_at) VALUES ('room-x','group','x','')"
        )
        for team in ("crew", "other"):
            await c.execute(
                "INSERT INTO teams(id, name, host, created_at, created_by, updated_at) VALUES (?,?,'mini','','ayman','')",
                (team, team),
            )
    await decisions.since(hub.db, NOW - timedelta(days=1))  # switched on yesterday
    return hub


async def card(
    h,
    cid: str,
    said: list[str],
    *,
    team: str = "crew",
    hours: float = 1,
    title: str = "Paint the shed",
) -> None:
    at = decisions._iso(NOW - timedelta(hours=hours))  # noqa: SLF001
    async with h.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,'room-x','system','task','x','')",
            (cid,),
        )
        await c.execute(
            "INSERT INTO tasks(message_id, state, team_id, title, updated_at) VALUES (?,'completed',?,?,?)",
            (cid, team, title, at),
        )
        await c.execute(
            "INSERT INTO task_handoffs(task_id, author_id, goal, decisions, files, next_steps, updated_at)"
            " VALUES (?,'maker','g',?,'[]','[]',?)",
            (cid, json.dumps(said), at),
        )


async def ids(h) -> list[str]:
    return [x["card"] for x in (await decisions.new(h.db, who("librarian"), 20, NOW))["cards"]]


async def test_only_listed_teams_decisions_since_the_switch_are_handed_out(on):
    await card(on, "a", ["The shed is painted green"])
    await card(on, "none", [])
    await card(on, "theirs", ["x"], team="other")
    await card(on, "before", ["x"], hours=30)
    await card(on, "shut", ["The salary is 90000"], title="Payroll salary")
    assert await ids(on) == ["a"]
    with pytest.raises(HubError):
        await decisions.new(on.db, who("maker"), 20, NOW)
    assert await decisions.due(on.db, NOW) == 0  # one, and it is an hour old
    assert await decisions.due(on.db, NOW + timedelta(hours=12)) == 1


async def test_an_outcome_ends_it_and_is_told_with_the_card(on):
    await card(on, "a", ["The shed is painted green"])
    lib = who("librarian")
    for bad in (
        ("a", "added", ""),
        ("a", "done", NOTE_ID),
        ("nope", "ignored", ""),
        ("a", "added", "x"),
    ):
        with pytest.raises(HubError):
            await decisions.done(on.db, lib, *bad, now=NOW)
    await decisions.done(on.db, lib, "a", "updated", NOTE_ID, now=NOW)
    assert await ids(on) == []
    assert await decisions.of(on.db, "a") == {"outcome": "updated", "note_id": NOTE_ID}
    assert "green" not in str(
        [dict(r) for r in await on.db.fetchall("SELECT * FROM brain_decisions")]
    )


async def test_projects_without_a_current_note_go_to_the_librarian_once_per_comparison(
    on, monkeypatch
):
    monkeypatch.setattr(decisions, "PROJECTS", True)

    async def compared(day: str, **found) -> None:
        row = json.dumps({"day": day, "say_on": None, "found": {"why": None, **found}})
        async with on.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,'')"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (gaps.STATE_KEY, row),
            )

    mine, theirs = {"subject": "crew", "kinds": ["team"]}, {"subject": "other", "kinds": ["team"]}
    await compared("2027-01-02", no_note=[mine, theirs], old=[])
    assert await decisions.projects_due(on.db) == 1  # only the listed team's is the librarian's
    got = await decisions.new(on.db, who("librarian"), 20, NOW)
    assert [(p["project"], p["why"], p["write"]) for p in got["projects"]] == [
        ("crew", "no note", True),
        ("other", "no note", False),
    ]
    assert await decisions.projects_due(on.db) == 0  # the same comparison calls no second pass
    await compared("2027-01-03", no_note=[mine], old=[])
    assert await decisions.projects_due(on.db) == 1
    async with on.db.write() as c:  # notes that could not be read: no lists, so no work
        await c.execute("DELETE FROM hub_state WHERE key=?", (gaps.STATE_KEY,))
    await compared("2027-01-04", no_note=[], old=[])
    assert await decisions.projects_due(on.db) == 0


async def test_without_the_gate_a_waiting_card_calls_him_once_an_interval_not_every_look(on):
    await on.make("librarian")
    await card(on, "a", ["The shed is painted green"], hours=13)
    async with on.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO librarian_state(id, last_pass_at, brain_updates_seq) VALUES (1, ?, 0)",
            (decisions._iso(NOW - timedelta(hours=5)),),  # noqa: SLF001
        )

    async def look(after: timedelta) -> str | None:
        return await librarian.check_librarian(on.db, None, clock=lambda: NOW + after)

    assert "1 finished cards wait" in (await look(timedelta()) or "")
    for minutes in (5, 10, 180):
        assert await look(timedelta(minutes=minutes)) is None
    assert await look(timedelta(hours=4, minutes=1)) is not None  # still not judged: asked again
