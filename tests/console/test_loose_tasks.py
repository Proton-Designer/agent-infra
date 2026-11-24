"""TASK-162: the old Work board is retired (redirects), and tasks that belong to no team show as "Loose tasks" on Directives."""

from __future__ import annotations

import pytest

from hub.console.loose import STAGE_OF, is_test_poster
from tests.console.test_console import HX, client, fake_probe, login
from tests.console.test_teams_db import make_team
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio


async def seed(hub):
    hub.app.state.console_probe = fake_probe()
    for a in ("w1", "selftest"):
        await hub.make(a)
    t = {}
    for key, who, body in (
        ("open", "w1", "loose open task"),
        ("working", "w1", "loose working <i>x</i>"),
        ("done", "w1", "loose finished task"),
        ("failed", "w1", "loose failed task"),
        ("test", "selftest", "selftest probe task"),
        ("team", "w1", "belongs to a team"),
    ):
        t[key], _ = await add_message(hub, who, body=body, kind="task", task=True)
    return t


async def states(hub, t, **by_key):
    async with hub.db.write() as c:
        for key, st in by_key.items():
            await c.execute(
                "UPDATE tasks SET state=?, assignee_id='w1' WHERE message_id=?", (st, t[key])
            )


async def frag(c, q=""):
    r = await c.get(f"/dashboard/fragments/loose-tasks{q}")
    assert r.status_code == 200
    return r.text


async def test_old_board_urls_redirect_to_directives_and_the_old_post_routes_are_gone(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    for path in (
        "/dashboard/work/board",
        "/dashboard/work/board?goal=none",
        "/dashboard/fragments/work",
    ):
        r = await c.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/dashboard/work", path
    anon = client(hub.app)
    assert (await anon.get("/dashboard/work/board")).headers[
        "location"
    ] == "/dashboard/work"  # /work then asks for the login
    assert (await anon.get("/dashboard/work")).status_code == 303
    for path in ("/dashboard/work/goals", "/dashboard/work/tasks", "/dashboard/work/tasks/x/state"):
        assert (
            await c.post(path, headers=HX, data={"title": "x", "state": "working"})
        ).status_code in (404, 405), path
    page = (await c.get("/dashboard/work")).text
    assert "Task board" not in page and "/dashboard/work/board" not in page and 'id="loose"' in page
    assert "New Directive" in page and "New goal" not in page


async def test_loose_tasks_exclude_team_tasks_finished_ones_and_test_posters_by_default(hub):
    t = await seed(hub)
    c = await login(hub)
    await make_team(c)
    await states(hub, t, working="working", done="completed", failed="failed")
    async with hub.db.write() as c2:
        await c2.execute("UPDATE tasks SET team_id='real1' WHERE message_id=?", (t["team"],))
    h = await frag(c)
    assert (
        "loose open task" in h and "loose working &lt;i&gt;x&lt;/i&gt;" in h and "<i>x</i>" not in h
    )
    assert "belongs to a team" not in h  # a team task is not loose
    assert "loose finished task" not in h and "loose failed task" not in h  # open only by default
    assert (
        "selftest probe task" not in h and "1 hidden" in h
    )  # test poster hidden, and the count says so
    assert "Backlog" in h and "In progress" in h and "Complete" not in h
    # toggles
    h = await frag(c, "?done=1")
    assert "loose finished task" in h and "loose failed task" in h and "Complete" in h
    assert 'class="t-chip blocker">failed' in h and "selftest probe task" not in h
    h = await frag(c, "?tests=1")
    assert "selftest probe task" in h and ">test<" in h and "hidden)" not in h
    assert "belongs to a team" not in await frag(c, "?done=1&tests=1")


async def test_state_to_stage_mapping_matches_the_team_pipeline_and_posters_are_classified():
    assert STAGE_OF == {
        "submitted": "backlog", "working": "in_progress", "input_required": "blocked",
        "review": "review", "completed": "complete", "failed": "complete", "canceled": "complete",
    }  # fmt: skip
    from hub.teams.pipeline import stage_of

    for state, stage in STAGE_OF.items():
        assert stage_of(state, state == "input_required") == stage
    assert all(
        is_test_poster(p)
        for p in ("selftest", "redteam-1", "val-x", "scratch-team-lead-1", "e2e-night-lead-1")
    )
    assert not any(is_test_poster(p) for p in ("ayman", "librarian", "spectre", "kg-lead-1", None))


async def test_loose_fragment_is_owner_only_and_empty_state_is_one_quiet_line(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    assert "No loose tasks open right now" in await frag(c)
    tok = await hub.make("w9")
    assert (await client(hub.app).get("/dashboard/fragments/loose-tasks")).status_code in (303, 401)
    assert (
        await client(hub.app, cookies={"hub_session": tok}).get("/dashboard/fragments/loose-tasks")
    ).status_code == 403
