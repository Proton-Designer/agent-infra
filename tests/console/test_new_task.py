"""WORK-PROJECTS W2 console: the New task drawer, its "Goes to" part, adding and Undo."""

from __future__ import annotations

import pytest

from tests.console.test_console import HX, fake_probe, login
from tests.console.test_task195_console import seed
from tests.console.test_teams_db import make_team

pytestmark = pytest.mark.asyncio
HOSTILE = '<img src=x onerror=alert(1)> "q"'


async def setup(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    await hub.make("real1-lead-1", scopes=["hub:read", "hub:send", "hub:tasks"])
    pid, _ = await seed(hub)
    return c, pid


async def post(c, **data):
    return await c.post("/dashboard/work/tasks", headers=HX, data=data)


async def test_the_form_shows_the_project_and_who_it_goes_to(hub):
    c, pid = await setup(hub)
    plain = (await c.get("/dashboard/work/tasks/new")).text
    assert "What needs doing?" in plain and "Goes to" not in plain and ">Me</option>" in plain
    assert '<details data-qa="task-more">' in plain
    full = (await c.get(f"/dashboard/work/tasks/new?project={pid}&more=1")).text
    assert f'<option value="{pid}" selected>' in full and "Goes to" in full
    assert "The lead decides" in full and "Who checks it" in full
    assert '<details data-qa="task-more" open>' in full
    part = (await c.get(f"/dashboard/work/tasks/new/goes?project={pid}")).text
    assert "Goes to" in part and "<form" not in part
    for page in ("/dashboard", "/dashboard/work"):
        assert "/dashboard/work/tasks/new" in (await c.get(page)).text, page


async def test_add_then_undo_and_a_hostile_title_stays_text(hub):
    c, pid = await setup(hub)
    r = await post(c, project=pid, title=HOSTILE, due="2027-01-15", priority="high")
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["said"].startswith("Added to Build it.") and "lead has it" in got["said"]
    popup = (await c.get(f"/dashboard/work/tasks/{got['id']}")).text
    assert "<img src=x" not in popup and "&lt;img src=x" in popup
    assert (await c.post(f"/dashboard/work/tasks/{got['id']}/undo", headers=HX)).status_code == 200
    again = await c.post(f"/dashboard/work/tasks/{got['id']}/undo", headers=HX)
    assert again.status_code == 409, again.text


async def test_a_team_that_has_no_agents_yet_gets_the_task_with_nobody(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    pid, _ = await seed(hub)
    r = await post(c, project=pid, title="Write it")
    assert r.status_code == 200 and "Nobody has it yet" in r.json()["said"], r.text
    named = await post(c, project=pid, title="Write it", assignee="real1-engineer-1")
    assert named.status_code == 422 and "not set up yet" in named.text


async def test_refusals_say_why_and_need_the_csrf_header(hub):
    c, pid = await setup(hub)
    assert (await c.post("/dashboard/work/tasks", data={"title": "x"})).status_code == 403
    assert (await post(c, title="  ")).status_code == 422
    gone = await post(c, project="01NOSUCHPROJECT", title="x")
    assert gone.status_code == 404 and "not there any more" in gone.text
    part = (await c.get("/dashboard/work/tasks/new/goes?project=01NOSUCHPROJECT")).text
    assert "not there any more" in part
    bad = await post(c, project=pid, title="x", reviewer="nobody-here")
    assert bad.status_code in (200, 422), bad.text  # 200 while checking is off: said in the line
    if bad.status_code == 200:
        assert "checker" in bad.json()["said"]


async def test_picking_an_owner_for_an_ownerless_project_sets_it(hub):
    c, pid = await setup(hub)
    async with hub.db.write() as w:
        await w.execute("DELETE FROM goal_assignees WHERE goal_id=?", (pid,))
        await w.execute("UPDATE goals SET team_id=NULL WHERE id=?", (pid,))
    form = (await c.get(f"/dashboard/work/tasks/new?project={pid}")).text
    assert "Nobody owns this project yet" in form and 'value="team:real1"' in form
    r = await post(c, project=pid, title="Write it", owner="team:real1")
    assert r.status_code == 200, r.text
    assert "lead has it" in r.json()["said"], r.text
