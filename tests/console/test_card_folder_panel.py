"""Item 44: the card on the console shows its work folder: the branch, what changed in it, why it was kept."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.teams import card_folders
from tests.console.test_console import HX
from tests.console.test_new_task import setup
from tests.console.test_new_task_files import OWNER

pytestmark = pytest.mark.asyncio


async def test_the_card_shows_its_folder_and_a_hostile_file_name_stays_text(hub):
    c, pid = await setup(hub)
    made = await c.post(
        "/dashboard/work/tasks", headers=HX, data={"project": pid, "title": "Paint"}
    )
    card = made.json()["id"]
    url = f"/dashboard/work/tasks/{card}"
    assert 'data-qa="task-folder"' not in (await c.get(url)).text  # no folder, no empty heading
    row = await hub.db.fetchone("SELECT team_id FROM tasks WHERE message_id=?", (card,))
    team, state = row["team_id"], hub.app.state
    bad = "M <img src=x onerror=alert(1)>.txt"
    got = {"path": "/x/shed-wt/card-1", "branch": "card/1", "base": "abcdef1234", "files": [bad]}
    now = datetime.now(UTC)
    await card_folders.report(hub.db, state, OWNER, team, card, "mini", got, now)
    panel = (await c.get(url)).text
    assert 'data-qa="task-folder"' in panel and "card/1" in panel and "/x/shed-wt/card-1" in panel
    assert "<img src=x" not in panel and "&lt;img src=x" in panel
    assert "task-folder-commits" not in panel  # no commit yet, nothing to link
    url_ = "https://github.com/acme/shed/compare/abc123...def456"
    for sent, shown in ((url_, True), ("javascript:alert(1)", False), ("https://evil.test/x", False)):  # fmt: skip
        more = got | {"commits": 3, "unpushed": 1, "url": sent}
        await card_folders.report(hub.db, state, OWNER, team, card, "mini", more, now)
        panel = (await c.get(url)).text
        assert (f'href="{url_}"' in panel) is shown and ("1 more not pushed yet" in panel) is shown
        assert ("3 commits, not on GitHub" in panel) is not shown and "javascript:" not in panel
    kept = {"path": "/x/shed-wt/card-1", "branch": "card/1", "kept": "unsaved changes: a.txt"}
    await card_folders.report(hub.db, state, OWNER, team, card, "mini", kept, now)
    assert "unsaved changes: a.txt" in (await c.get(url)).text
