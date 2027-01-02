"""Item 15, piece 2: a finished card's decisions are handed to the librarian until it says what it did with them."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.brain import decisions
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
            "INSERT OR IGNORE INTO rooms(id, kind, name, created_at) VALUES ('room-x','team','x','')"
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
