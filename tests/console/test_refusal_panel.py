"""Item 41: the card on the console shows a refusal, the button, and the answer marked as not checked."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.teams import refusals
from tests.console.test_console import HX
from tests.console.test_new_task import setup

pytestmark = pytest.mark.asyncio


async def test_ayman_presses_on_the_card_and_finds_the_answer_there(hub):
    c, pid = await setup(hub)
    state = hub.app.state
    made = await c.post(
        "/dashboard/work/tasks", headers=HX, data={"project": pid, "title": "Paint"}
    )
    card = made.json()["id"]
    url = f"/dashboard/work/tasks/{card}"
    row = await hub.db.fetchone(
        "SELECT team_id, assignee_id FROM tasks WHERE message_id=?", (card,)
    )
    async with hub.db.write() as w:
        await w.execute("UPDATE tasks SET state='working' WHERE message_id=?", (card,))
    team = await hub.db.fetchone("SELECT * FROM teams WHERE id=?", (row["team_id"],))
    at = datetime.now(UTC).isoformat()
    fact = [{"at": at, "model": "claude-opus-5-6", "kind": "cyber"}]
    await refusals.told(hub.db, state, team, row["assignee_id"], fact)
    assert "task-refused" not in (await c.get(url)).text  # switched off: nothing of it
    assert (await c.post(f"{url}/another-model", headers=HX)).status_code == 404
    state.settings.refusal_route = True
    await refusals.told(hub.db, state, team, row["assignee_id"], fact)
    panel = (await c.get(url)).text
    assert "The model refused this task" in panel and "computer security" in panel
    assert 'data-qa="another-model"' in panel and "Give it to another model" in panel
    assert (
        await c.post(f"{url}/another-model")
    ).status_code == 403  # not without his session's own form
    assert (await c.post(f"{url}/another-model", headers=HX)).status_code == 200
    panel = (await c.get(url)).text
    assert "By another model, not checked" in panel and refusals.FILE in panel
    assert 'data-qa="another-model"' not in panel  # one press, one answer
    again = await c.post(f"{url}/another-model", headers=HX)
    assert again.status_code == 409 and "already" in again.text
