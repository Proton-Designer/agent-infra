"""LEFTOVERS (item 35): a finished project is asked about and closes by itself; a member gone for days is asked about once."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.console import timefmt
from hub.messages import system_posts
from hub.teams import ask_owner, leftovers, service
from tests.auth.conftest import hub  # noqa: F401

NOW = datetime(2027, 1, 10, 12, 0, tzinfo=UTC)


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _card(h, card: str, state: str, goal: str | None, who: str | None, at: str) -> None:
    async with h.db.write() as c:
        await system_posts._ensure_dm(c, "system", "ayman")
        await c.execute(
            "INSERT OR IGNORE INTO rooms(id, kind, name, created_at) VALUES ('room-x', 'group', 'x', '')"
        )
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'room-x', 'system', 'task', 'x', '')",
            (card,),
        )
        await c.execute(
            "INSERT INTO tasks(message_id, state, goal_id, assignee_id, updated_at, title) VALUES (?,?,?,?,?, 'a card')",
            (card, state, goal, who, at),
        )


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
        await _card(h, f"{pid}-{n}", state, pid, None, _iso(NOW - age))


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
    await _card(on, "p1-new", "completed", "p1", None, _iso(NOW + timedelta(days=9)))
    # the old answer is put away and the new finished work is asked about in the same look, once
    assert await leftovers.sweep(on.db, st, NOW + timedelta(days=11)) == 1
    assert len(await _asks(on)) == 2
    assert await leftovers.sweep(on.db, st, NOW + timedelta(days=11)) == 0


async def test_a_new_card_takes_the_question_away(on):
    st = on.app.state
    await _project(on, "p1", ("completed",), timedelta(days=3))
    await leftovers.sweep(on.db, st, NOW)
    await _card(on, "p1-new", "working", "p1", None, _iso(NOW))
    await leftovers.sweep(on.db, st, NOW + timedelta(days=9))
    assert await _asks(on) == [] and await _status(on, "p1") == "active"


async def test_a_member_gone_is_asked_about_and_leaves_only_on_his_tap(on):
    st = on.app.state
    await _team(on)
    assert await leftovers.sweep(on.db, st, NOW) == 1  # the lead is never asked about
    [ask] = await _asks(on)
    assert ask["question"].startswith("gone-one (agent-hub) has been gone 4 days")
    assert json.loads(ask["options"]) == ["Take it off", "Keep it"]

    async def removed() -> str | None:
        row = await on.db.fetchone("SELECT removed_at FROM team_members WHERE agent_id='gone-one'")
        return row["removed_at"]

    await ask_owner.answer(on.db, st, ask_owner._voice("ayman"), ask["id"], 0, NOW)
    assert not await removed()
    await leftovers.sweep(on.db, st, NOW + timedelta(hours=1))
    assert await removed()
    agent = await on.db.fetchone("SELECT revoked_at FROM agents WHERE id='gone-one'")
    assert agent["revoked_at"] is None  # it can be added again


async def test_no_answer_keeps_the_member(on):
    st = on.app.state
    await _team(on)
    await leftovers.sweep(on.db, st, NOW)
    await leftovers.sweep(on.db, st, NOW + timedelta(days=8))
    row = await on.db.fetchone("SELECT removed_at FROM team_members WHERE agent_id='gone-one'")
    assert row["removed_at"] is None
    assert await leftovers.sweep(on.db, st, NOW + timedelta(days=9)) == 0  # not asked again


async def test_a_member_with_work_or_just_heard_is_left_alone(on):
    st = on.app.state
    await _team(on)
    await _card(on, "k", "working", None, "gone-one", "")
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


async def test_a_member_gone_for_days_says_so_in_the_list(on):
    from hub.teams import service

    await _team(on)
    async with on.db.write() as c:
        await c.execute(
            "UPDATE presence SET heartbeat_at='2026-12-31T02:00:00.000Z' WHERE agent_id='gone-one'"
        )
    got = {m["agent_id"]: m for m in await service._members(on.db, "agent-hub")}  # noqa: SLF001
    # the day as the pages write it, in the hub's zone: still the 30th there
    assert got["gone-one"]["gone_since"] == timefmt.on12("2026-12-31T02:00:00.000Z")
    assert got["gone-one"]["gone_since"].startswith("Dec 30")
    assert got["gone-one"]["working_on"] == "gone since " + got["gone-one"]["gone_since"]


async def test_a_member_silent_on_purpose_is_never_asked_about(on):
    st = on.app.state
    await _team(on)

    async def set_(sql: str, *args) -> None:
        async with on.db.write() as c:
            await c.execute(sql, args)

    async def asked() -> int:
        return await leftovers.sweep(on.db, st, NOW)

    await set_("INSERT INTO asleep(agent_id, host, since) VALUES ('gone-one', 'mini', '')")
    assert await asked() == 0  # put to sleep
    await set_("DELETE FROM asleep")
    for status in ("paused", "stopped"):
        await set_("UPDATE teams SET status=? WHERE id='agent-hub'", status)
        assert await asked() == 0
        [row] = [
            m for m in await service._members(on.db, "agent-hub") if m["agent_id"] == "gone-one"
        ]
        assert not row.get("gone_since")
    await set_(
        "UPDATE teams SET status='running', updated_at=? WHERE id='agent-hub'",
        _iso(NOW - timedelta(hours=2)),
    )
    assert await asked() == 0  # started again a moment ago
    await set_("UPDATE teams SET updated_at='' WHERE id='agent-hub'")
    # woken a moment ago, not heard yet: the audit log keeps the row, so the same look three days later asks
    await set_(
        "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES ('a1', ?, 'host', 'sleep.awake', 'gone-one', '{}')",
        _iso(NOW - timedelta(hours=2)),
    )
    assert await asked() == 0
    assert await leftovers.sweep(on.db, st, NOW + timedelta(days=3)) == 1


def _answers_in_the_gap(h, monkeypatch, option: int) -> None:
    """His tap lands after the look has read the question and before it writes."""
    read, done = h.db.fetchone, []

    async def fetchone(sql, args=()):
        row = await read(sql, args)
        if sql.startswith("SELECT * FROM owner_asks") and row and not done:
            done.append(row)
            await ask_owner.answer(
                h.db, h.app.state, ask_owner._voice("ayman"), row["id"], option, NOW
            )
        return row

    monkeypatch.setattr(h.db, "fetchone", fetchone)


async def test_his_answer_between_the_read_and_the_default_wins(on, monkeypatch):
    st = on.app.state
    await _project(on, "p1", ("completed",), timedelta(days=3))
    await leftovers.sweep(on.db, st, NOW)
    _answers_in_the_gap(on, monkeypatch, 1)  # "Keep it open", as the default "close it" comes due
    await leftovers.sweep(on.db, st, NOW + timedelta(days=8))
    await leftovers.sweep(on.db, st, NOW + timedelta(days=8, hours=1))
    [ask] = await _asks(on)
    assert (ask["answer"], ask["answered_by"]) == (leftovers.KEEP_OPEN, "ayman")
    assert await _status(on, "p1") == "active"


async def test_his_answer_as_the_question_is_taken_away_is_not_lost(on, monkeypatch):
    st = on.app.state
    await _project(on, "p1", ("completed",), timedelta(days=3))
    await leftovers.sweep(on.db, st, NOW)
    await _card(on, "p1-new", "working", "p1", None, _iso(NOW))  # no longer finished
    _answers_in_the_gap(on, monkeypatch, 1)
    await leftovers.sweep(on.db, st, NOW + timedelta(hours=1))
    await leftovers.sweep(on.db, st, NOW + timedelta(hours=2))
    [ask] = await _asks(on)
    assert ask["answered_by"] == "ayman"
    kept = await on.db.fetchone("SELECT value FROM hub_state WHERE key='leftover:goal:p1'")
    assert '"by": "ayman"' in kept["value"]
