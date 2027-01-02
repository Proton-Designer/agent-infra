"""TASK-211: the one rule for who may be given a directive (hub/teams/assignable.py)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.teams import assignable as A

NOW = datetime(2026, 11, 26, 6, 0, tzinfo=UTC)


def row(aid: str = "a1", **kw) -> dict:
    return {"id": aid, "kind": "claude_code", "lifecycle": "permanent", "scopes": '["hub:tasks"]', "expires_at": None, "revoked_at": None, **kw}  # fmt: skip


@pytest.mark.parametrize(
    ("agent", "in_team", "want"),
    [
        (row(), False, True),
        (row(revoked_at="2026-11-25T00:00:00.000Z"), True, False),
        (row(expires_at="2026-11-26T05:59:00.000Z"), True, False),
        (row(expires_at="2026-11-27T00:00:00.000Z"), False, True),
        (row(kind="human"), False, False),
        (row(kind="system"), False, False),
        (row("brain-indexer", kind="sdk_worker"), False, False),
        (row("node-mini", kind="sdk_worker"), True, False),
        (row(scopes='["hub:read"]'), True, False),
        (row(scopes="not json"), False, False),
        (row("cc-mini-x-1a2b", lifecycle="session"), False, False),
        (row("cc-mini-x-1a2b", lifecycle="session"), True, True),
        (row(lifecycle="ephemeral"), False, False),
        (row("cc-named-by-hand"), False, True),  # the name never decides
    ],
)
def test_the_rule(agent: dict, in_team: bool, want: bool) -> None:
    assert A.assignable_agent(agent, in_team, NOW) is want


@pytest.mark.guard
def test_it_does_not_depend_on_the_console() -> None:
    from pathlib import Path

    assert "hub.console" not in Path(A.__file__).read_text()


@pytest.mark.asyncio
async def test_one_id_against_the_database(hub) -> None:
    await hub.make("real-one", scopes=["hub:read", "hub:tasks"])
    await hub.make("reader", scopes=["hub:read"])
    assert await A.is_assignable(hub.db, "real-one") is True
    assert await A.is_assignable(hub.db, "reader") is False
    assert await A.is_assignable(hub.db, "nobody") is False
