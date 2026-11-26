"""TASK-243 console: the task popup shows the ledger read only (escaped), the pipeline card says how many lines are OPEN, and
nothing of it appears with the flag off."""

from __future__ import annotations

import pytest

from hub.teams import ledger
from tests.console.test_console import fake_probe, login
from tests.console.test_task195_console import seed
from tests.console.test_teams_db import make_team

pytestmark = pytest.mark.asyncio


async def test_the_popup_and_card_show_the_ledger_only_with_the_flag(hub, monkeypatch):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    _, tid = await seed(hub)
    popup = f"/dashboard/agents/teams/real1/tasks/{tid}"
    board = "/dashboard/fragments/work/teams/real1/pipeline"
    async with hub.db.write() as w:
        for lid, kind, text in (("l1", "OPEN", "port <b>8700</b>?"), ("l2", "DECISION", "sqlite")):
            await w.execute(
                "INSERT INTO task_ledger(id, task_id, line_type, text, author_id, at)"
                " VALUES (?,?,?,?,'ayman','2026-11-26T09:00:00.000Z')",
                (lid, tid, kind, text),
            )
    off = (await c.get(popup)).text + (await c.get(board)).text
    assert "data-ledger" not in off and "data-open-lines" not in off
    monkeypatch.setattr(ledger, "ON", True)
    h = (await c.get(popup)).text
    assert "data-ledger" in h and "port &lt;b&gt;8700&lt;/b&gt;?" in h and "<b>8700</b>" not in h
    assert "1 open" in h and "sqlite" in h
    assert "data-open-lines>1 open<" in (await c.get(board)).text
