"""NODE-HEALTH: a wake left behind when a session re-registers under another id is noted, and the owner CLI clears it."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from hub import cli
from hub.agents import service
from hub.console import security
from hub.db.conn import Database
from hub.db.migrate import migrate, seed

SID = "c43482a8-1111-4222-8333-444455556666"
WAKE = {"type": "tmux", "target": {"session_id": SID}}


async def two_registrations(path: str) -> None:
    db = await Database.open(path)
    try:
        await migrate(db)
        await seed(db)
        for agent in ("lead", "cc-new"):
            await service.create_permanent(
                db, "test", id=agent, kind="claude_code", tier="local", scopes=["hub:read"]
            )
        await service.set_wake(db, "lead", WAKE, tier="local")
        assert await security.stale_wakes(db) == {}
        await service.set_wake(db, "cc-new", WAKE, tier="local")
        assert await security.stale_wakes(db) == {"lead": "cc-new"}
    finally:
        await db.close()


async def look(path: str) -> tuple[object, list[str], dict[str, str]]:
    db = await Database.open(path)
    try:
        row = await db.fetchone("SELECT wake FROM agents WHERE id='lead'")
        assert row is not None
        actors = await db.fetchall(
            "SELECT agent_id FROM audit_log WHERE action='agent.wake' AND target='lead' ORDER BY rowid"
        )
        return row["wake"], [a["agent_id"] for a in actors], await security.stale_wakes(db)
    finally:
        await db.close()


def test_the_stale_wake_is_noted_and_cleared_by_the_owner_cli(tmp_path):
    import asyncio

    path = str(tmp_path / "hub.db")
    asyncio.run(two_registrations(path))
    rows = security.access_rows(
        [{"id": "lead", "name": "Lead", "kind": "claude_code", "tier": "local", "age": "1 d", "used": "never",
          "expires": "never", "flag": ""}], [], {"lead": "cc-new"},
    )  # fmt: skip
    assert rows[0]["flag"] == "stale wake?" and "hub agent wake lead --clear" in rows[0]["detail"]
    assert rows[0]["detail"].startswith("Advisory") and "which session is real" in rows[0]["detail"]
    run = CliRunner().invoke
    assert run(cli.app, ["agent", "wake", "lead", "--db", path]).exit_code == 2  # nothing asked
    assert run(cli.app, ["agent", "wake", "nobody", "--clear", "--db", path]).exit_code == 2
    wake, _, _ = asyncio.run(look(path))
    assert json.loads(str(wake))["target"] == WAKE["target"]
    done = run(cli.app, ["agent", "wake", "lead", "--clear", "--db", path])
    assert (done.exit_code, done.output.strip()) == (0, "lead: wake cleared"), done.output
    wake, actors, stale = asyncio.run(look(path))
    assert wake is None and actors[-1] == "system-cli" and stale == {}


async def three_in_one_millisecond(path: str) -> list[dict[str, str]]:
    db = await Database.open(path)
    try:
        await migrate(db)
        await seed(db)
        for agent in ("lead", "cc-new", "aa-last"):
            await service.create_permanent(
                db, "test", id=agent, kind="claude_code", tier="local", scopes=["hub:read"]
            )
        said = []
        for agent in ("lead", "cc-new", "aa-last", "lead"):
            await service.set_wake(db, agent, WAKE, tier="local")
            said.append(await security.stale_wakes(db))
        return said
    finally:
        await db.close()


def test_the_newest_registration_wins_even_within_one_millisecond(tmp_path, monkeypatch):
    """The audit log's clock has millisecond steps: registrations that share one are ordered by when they were written."""
    import asyncio

    from hub.auth import audit

    monkeypatch.setattr(audit, "now", lambda: "2026-01-01T00:00:00.000Z")
    said = asyncio.run(three_in_one_millisecond(str(tmp_path / "hub.db")))
    assert said == [
        {},
        {"lead": "cc-new"},
        {"lead": "aa-last", "cc-new": "aa-last"},
        {"cc-new": "lead", "aa-last": "lead"},
    ]
