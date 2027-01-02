"""LEFTOVERS (item 35): a finished project is asked about and closes by itself; a member gone for days is asked about once."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.teams import ask_owner, leftovers
from tests.auth.conftest import hub  # noqa: F401

NOW = datetime(2027, 1, 10, 12, 0, tzinfo=UTC)


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _team(h) -> None:
    for who in ("boss", "gone-one"):
        await h.make(who)
    async with h.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, lead_agent_id, created_at, created_by, updated_at, status)"
            " VALUES ('agent-hub', 'Agent Hub', 'mini', 'boss', '', 'ayman', '', 'running')"
        )
        for who in ("boss", "gone-one"):
            await c.execute(
                "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('agent-hub', ?, 'x', 'm', '')",
                (who,),
            )
            await c.execute("UPDATE agents SET kind='claude_code' WHERE id=?", (who,))
            await c.execute(
                "INSERT OR REPLACE INTO presence(agent_id, status, heartbeat_at, connected) VALUES (?, 'offline', ?, 0)",
                (who, _iso(NOW - timedelta(days=4))),
            )


async def _project(h, pid: str, states: tuple[str, ...], age: timedelta) -> None:
    async with h.db.write() as c:
        await c.execute(
            "INSERT INTO goals(id, title, status, created_at, updated_at, definition_of_done)"
            " VALUES (?, 'Paint the shed', 'active', '2027', '2027', '')",
            (pid,),
        )
        for n, state in enumerate(states):
            await c.execute(
                "INSERT INTO tasks(message_id, state, goal_id, updated_at, title) VALUES (?,?,?,?, 'a card')",
                (f"{pid}-{n}", state, pid, _iso(NOW - age)),
            )


async def _asks(h) -> list[dict]:
    return [dict(r) for r in await h.db.fetchall("SELECT * FROM owner_asks ORDER BY rowid")]


async def _status(h, pid: str) -> str:
    return (await h.db.fetchone("SELECT status FROM goals WHERE id=?", (pid,)))["status"]


@pytest.fixture
def on(hub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(hub.app.state.settings, "leftovers", True)
    monkeypatch.setattr("hub.machines.vitals._started", NOW - timedelta(days=30))
    return hub


async def test_off_by_default_nothing_is_asked(hub):  # noqa: F811
    await _project(hub, "p1", ("completed",), timedelta(days=3))
    assert await leftovers.sweep(hub.db, hub.app.state, NOW) == 0
    assert await _asks(hub) == []


async def test_a_finished_project_is_asked_about_once_and_closes_after_a_week(on):
    st = on.app.state
    await _project(on, "p1", ("completed", "completed", "canceled"), timedelta(days=3))
    await _project(on, "open", ("completed", "working"), timedelta(days=3))
    await _project(on, "fresh", ("completed",), timedelta(hours=2))
    assert await leftovers.sweep(on.db, st, NOW) == 1
    [ask] = await _asks(on)
    assert "Paint the shed" in ask["question"] and "all 2 cards" in ask["question"]
    assert (
        await leftovers.sweep(on.db, st, NOW + timedelta(hours=1)) == 0
    )  # once; "fresh" is not a day old
    assert await _status(on, "p1") == "active"
    await leftovers.sweep(on.db, st, NOW + timedelta(days=8))
    assert await _status(on, "p1") == "done"
    assert await _status(on, "open") == "active"
    [change] = await on.db.fetchall("SELECT by, what FROM project_changes WHERE goal_id='p1'")
    assert (change["by"], change["what"]) == ("system", "done")  # never recorded as his


async def test_keep_it_open_stays_until_there_is_new_finished_work(on):
    st = on.app.state
    await _project(on, "p1", ("completed",), timedelta(days=3))
    await leftovers.sweep(on.db, st, NOW)
    [ask] = await _asks(on)
    await ask_owner.answer(on.db, st, ask_owner._voice("ayman"), ask["id"], 1, NOW)
    await leftovers.sweep(on.db, st, NOW + timedelta(days=9))
    assert await _status(on, "p1") == "active" and len(await _asks(on)) == 1
    async with on.db.write() as c:
        await c.execute(
            "INSERT INTO tasks(message_id, state, goal_id, updated_at, title) VALUES ('p1-new','completed','p1',?,'more')",
            (_iso(NOW + timedelta(days=9)),),
        )
    await leftovers.sweep(on.db, st, NOW + timedelta(days=11))  # the old answer is put away
    assert await leftovers.sweep(on.db, st, NOW + timedelta(days=11)) == 1


async def test_a_new_card_takes_the_question_away(on):
    st = on.app.state
    await _project(on, "p1", ("completed",), timedelta(days=3))
    await leftovers.sweep(on.db, st, NOW)
    async with on.db.write() as c:
        await c.execute(
            "INSERT INTO tasks(message_id, state, goal_id, updated_at, title) VALUES ('p1-new','working','p1',?,'more')",
            (_iso(NOW),),
        )
    await leftovers.sweep(on.db, st, NOW + timedelta(days=9))
    assert await _asks(on) == [] and await _status(on, "p1") == "active"


async def test_a_member_gone_with_no_work_is_asked_about_and_leaves(on):
    st = on.app.state
    await _team(on)
    assert await leftovers.sweep(on.db, st, NOW) == 1  # the lead is never asked about
    [ask] = await _asks(on)
    assert ask["question"].startswith("gone-one (agent-hub) has been gone 4 days")
    assert json.loads(ask["options"]) == ["Take it off", "Keep it"]
    await leftovers.sweep(on.db, st, NOW + timedelta(days=4))
    row = await on.db.fetchone("SELECT removed_at FROM team_members WHERE agent_id='gone-one'")
    assert row["removed_at"]
    agent = await on.db.fetchone("SELECT revoked_at FROM agents WHERE id='gone-one'")
    assert agent["revoked_at"] is None  # it can be added again


async def test_a_member_with_work_or_just_heard_is_left_alone(on):
    st = on.app.state
    await _team(on)
    async with on.db.write() as c:
        await c.execute(
            "INSERT INTO tasks(message_id, state, assignee_id, updated_at, title) VALUES ('k','working','gone-one','', 'x')"
        )
    assert await leftovers.sweep(on.db, st, NOW) == 0
    async with on.db.write() as c:
        await c.execute("DELETE FROM tasks")
        await c.execute(
            "UPDATE presence SET heartbeat_at=? WHERE agent_id='gone-one'", (_iso(NOW),)
        )
    assert await leftovers.sweep(on.db, st, NOW) == 0


async def test_an_overdue_restart_drill_is_told_to_the_lead_once(on, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "d"))
    from hub.console.dod import evidence_dir

    folder = evidence_dir(on.app.state.settings)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "drill-restart-20261122T090000Z.txt").write_text("RESULT: PASS\n")
    await _team(on)
    async with on.db.write() as c:
        await c.execute("UPDATE presence SET heartbeat_at=?", (_iso(NOW),))
    await leftovers.sweep(on.db, on.app.state, NOW)
    await leftovers.sweep(on.db, on.app.state, NOW + timedelta(days=1))
    told = await on.db.fetchall("SELECT body FROM messages WHERE body LIKE 'The restart drill%'")
    assert len(told) == 1 and "49 days ago" in told[0]["body"]
