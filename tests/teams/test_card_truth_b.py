# ruff: noqa: F811
"""CARD-TRUTH B: stopped teams' cards are held off the board, no task without a title, and the old junk is archived."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.delivery import digest
from hub.limits import Limits
from hub.messages import service as messages
from hub.rooms.errors import HubError
from hub.teams import cardtruth, pipeline
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_truth import card, repo, setup, state_of  # noqa: F401

OWNER = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "t")


def iso(days: float) -> str:
    return (
        (datetime.now(UTC) - timedelta(days=days))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


async def stop_team(hub, days: float) -> None:
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='stopped' WHERE id='kg2'")
        await c.execute(  # the trigger stamped status_at now: put it where the test wants it
            "UPDATE teams SET updated_at=?, status_at=? WHERE id='kg2'", (iso(days), iso(days))
        )


async def ids(hub, **kw) -> set[str]:
    return {t["id"] for t in await pipeline.list_tasks(hub.db, OWNER, **kw)}


async def test_the_cards_of_a_team_stopped_for_over_a_week_are_held_off_the_board_and_come_back(
    hub, repo
):
    team = await setup(hub, repo)
    a = await card(hub, team, "backlog card", "backlog")
    b = await card(hub, team, "in review", "review")
    await stop_team(hub, 3)  # stopped only 3 days: still on the board
    assert {a, b} <= await ids(hub)
    assert await cardtruth.held_teams(hub.db) == [] and await cardtruth.line(hub.db) == ""
    await stop_team(hub, 10)
    held = await cardtruth.held_teams(hub.db)
    assert (
        len(held) == 1
        and held[0]["id"] == "kg2"
        and held[0]["cards"] == 2
        and held[0]["days"] >= 10
    )
    assert not ({a, b} & await ids(hub))  # across teams: gone from the active board
    assert {a, b} <= await ids(hub, team="kg2")  # the team's own page still has them
    assert "held" in await pipeline.list_pipeline(hub.db, OWNER, "kg2")
    line = await cardtruth.line(hub.db)
    assert "2 cards" in line and "stopped 10 d" in line and "come back when the team runs" in line
    assert "2 cards" in (await digest.build(hub.db))["text"]  # the briefing carries the one line
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running', updated_at=? WHERE id='kg2'", (iso(0),))
    assert {a, b} <= await ids(hub)  # the team runs again: they are back
    assert await cardtruth.line(hub.db) == "" and "held" not in await pipeline.list_pipeline(
        hub.db, OWNER, "kg2"
    )


async def test_a_stopped_teams_finished_cards_are_not_held_only_open_ones(hub, repo):
    team = await setup(hub, repo)
    done = await card(hub, team, "finished", "backlog")
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (done,))
    await stop_team(hub, 20)
    assert await cardtruth.held_teams(hub.db) == []  # nothing open: nothing held
    assert done in await ids(hub)


async def junk_card(hub, team, days: float) -> str:
    task = await card(hub, team, "will lose its title", "backlog")
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET title=NULL, team_id=NULL, updated_at=? WHERE message_id=?",
            (iso(days), task),
        )
        await c.execute(  # no title anywhere: the message did not carry one either
            "UPDATE messages SET data=json_remove(data, '$.task.title') WHERE id=?", (task,)
        )
    return task


async def test_a_task_without_a_title_cannot_be_made_whoever_makes_it(hub, repo):
    team = await setup(hub, repo)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    for data in (None, {}, {"task": {}}, {"task": {"title": "  "}}, {"task": "x"}):
        with pytest.raises(HubError) as e:
            await messages.send_message(
                hub.db,
                OWNER,
                room,
                "do a thing",
                data=data,
                kind="task",
                task=True,
                limits=Limits(),
            )
        assert e.value.status_code == 422 and "title" in str(e.value.detail), data
    r = await team.call(
        "lead", "POST", "/v1/teams/kg2/tasks", json={"title": "   ", "assignee": "kg2-engineer-1"}
    )
    assert r.status_code == 422  # the team route refused it already
    ok = await messages.send_message(hub.db, OWNER, room, "x", data={"task": {"title": "fine", "spec": "s", "inputs": []}}, kind="task", task=True, limits=Limits())  # fmt: skip
    assert ok["id"]


async def test_old_cards_with_no_title_and_no_team_are_archived_not_deleted_and_the_rest_left_alone(
    hub, repo
):
    team = await setup(hub, repo)
    old = await junk_card(hub, team, 10)
    recent = await junk_card(
        hub, team, 2
    )  # an A2A task of the last days may still be answered: left
    real = await card(hub, team, "a real card", "backlog")
    assert [j["id"] for j in await cardtruth.junk(hub.db)] == [old]  # fmt: skip
    assert await cardtruth.archive_junk(hub.db) == [old]
    assert await state_of(hub, old) == "canceled"  # archived, still there
    assert await hub.db.fetchone(
        "SELECT 1 FROM audit_log WHERE target=? AND detail LIKE '%archive%'", (old,)
    )
    assert await state_of(hub, recent) == "submitted" and await state_of(hub, real) == "submitted"
    assert await cardtruth.archive_junk(hub.db) == []  # once


async def test_a_title_the_sender_wrote_reaches_the_board_and_a_teamless_card_is_archived_whatever_its_title(
    hub, repo
):
    """Prod: 65 tasks posted outside a team had their title only in the message; one of them was archived as 'no title'."""
    team = await setup(hub, repo)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    sent = await messages.send_message(hub.db, OWNER, room, "x", data={"task": {"title": "  v1 step 1  ", "spec": "s", "inputs": []}}, kind="task", task=True, limits=Limits())  # fmt: skip
    row = await hub.db.fetchone("SELECT title FROM tasks WHERE message_id=?", (sent["id"],))
    assert row["title"] == "v1 step 1"  # the write path sets the column
    old = await junk_card(hub, team, 10)
    async with hub.db.write() as c:  # the old rows: title only in the message
        await c.execute(
            "UPDATE tasks SET title=NULL, team_id=NULL, updated_at=? WHERE message_id=?",
            (iso(10), sent["id"]),
        )
    found = {j["id"]: j["why"] for j in await cardtruth.junk(hub.db)}
    assert found == {
        old: "no team",
        sent["id"]: "no team",
    }  # CARD-TRUTH C2: nobody's, titled or not
    assert (
        await cardtruth.backfill_titles(hub.db) == 1
    )  # the board still shows the title the sender wrote
    row = await hub.db.fetchone("SELECT title FROM tasks WHERE message_id=?", (sent["id"],))
    assert row["title"] == "v1 step 1"
    assert sorted(await cardtruth.archive_junk(hub.db)) == sorted([old, sent["id"]])
    assert await state_of(hub, sent["id"]) == "canceled"  # canceled, still there
    note = await hub.db.fetchone(
        "SELECT detail FROM audit_log WHERE action='task.stage' AND target=? ORDER BY rowid DESC",
        (sent["id"],),
    )
    assert "no team" in note["detail"] and "not deleted" in note["detail"]
    assert await cardtruth.backfill_titles(hub.db) == 0  # idempotent
