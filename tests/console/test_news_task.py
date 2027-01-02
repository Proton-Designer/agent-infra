"""Item 38: a story of the source "News" becomes a task like any other: with its headline and link, marked as outside words, once."""

from __future__ import annotations

import pytest

from hub.owners.service import REPORT_SOURCES
from tests.console.test_console import HX
from tests.console.test_home_next import plain
from tests.console.test_new_task import HOSTILE, post, setup
from tests.console.test_news_page import URL, story

pytestmark = pytest.mark.asyncio


async def body(hub, task: str) -> str:
    r = await hub.db.fetchone("SELECT body FROM messages WHERE id=?", (task,))
    return r["body"]


async def test_the_drawer_offers_it_and_the_form_is_filled_in(hub):
    hub.app.state.settings.board = "shadow"  # News is shown on the new Home only
    c, _ = await setup(hub)
    await story(hub, "a", line=HOSTILE)
    page = (await c.get(URL)).text
    assert 'hx-get="/dashboard/work/tasks/new?news=a"' in page and "Make a task" in page
    form = (await c.get("/dashboard/work/tasks/new?news=a")).text
    assert "Look into: &lt;img src=x" in form and "<img" not in form
    assert '<input type="hidden" name="news" value="a">' in form
    for other in ("", "?news=gone", "?news=%3Cimg%3E"):
        form = (await c.get(f"/dashboard/work/tasks/new{other}")).text
        assert "From News" not in form and "Look into" not in form


async def test_one_story_is_one_task_until_it_is_taken_back(hub):
    hub.app.state.settings.board = "shadow"
    c, pid = await setup(hub)
    await story(hub, "a")
    got = await post(
        c, project=pid, title="Look into: A model is out", details="Is it cheaper?", news="a"
    )
    assert got.status_code == 200, got.text
    task = got.json()["id"]
    said = await body(hub, task)
    assert said.index("Is it cheaper?") < said.index("not Ayman's") < said.index("> A model is out")
    assert "https://lab.example/a" in said
    page = (await c.get(URL)).text
    assert "Open the task" in plain(page) and f"/dashboard/work/tasks/{task}" in page
    again = await post(c, project=pid, title="Once more", news="a")
    assert again.status_code == 409 and "a task already" in again.text
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM tasks WHERE title='Once more'"))[
        "n"
    ] == 0
    assert (await c.post(f"/dashboard/work/tasks/{task}/undo", headers=HX)).status_code == 200
    assert "Make a task" in (await c.get(URL)).text
    mine = await post(c, project="none", title="Mine now", news="a")
    assert (
        mine.status_code == 200
        and f"/dashboard/work/loose/{mine.json()['id']}" in (await c.get(URL)).text
    )


async def test_only_a_chosen_story_and_no_agent_can_claim_one(hub):
    c, _ = await setup(hub)
    gone = await post(c, project="none", title="x", news="gone")
    assert gone.status_code == 404 and "no longer there" in gone.text
    assert await hub.db.fetchone("SELECT 1 FROM tasks WHERE title='x'") is None
    assert "news" not in REPORT_SOURCES
