"""WORK-PROJECTS W1: project cards say what they wait for, the pipeline filters by project and groups by team or assignee, and one
task panel serves every card and row."""

from __future__ import annotations

import pytest

from tests.console.test_loose_tasks import frag
from tests.console.test_task_stacks import seed

pytestmark = pytest.mark.asyncio

HOSTILE = '<img src=x onerror=alert(1)>"‮'


async def projects(hub):
    """p1 (team real1, a task of it blocked on Ayman), p2 (nobody owns it, hostile title); `solo` is w1's task of no team."""
    c, t = await seed(hub)
    async with hub.db.write() as db:
        for pid, title, team, dod in (
            ("p1", "Ship it", "real1", None),
            ("p2", HOSTILE, None, "done when"),
        ):
            await db.execute(
                "INSERT INTO goals(id,title,status,team_id,definition_of_done,created_at,updated_at)"
                " VALUES (?,?,'active',?,?,'2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')",
                (pid, title, team, dod),
            )
        await db.execute(
            "UPDATE tasks SET goal_id='p1', due_at='2027-01-05T12:00:00Z' WHERE message_id=?",
            (t["a"],),
        )
        await db.execute("UPDATE tasks SET assignee_id='w1' WHERE message_id=?", (t["solo"],))
        await db.execute(
            "INSERT INTO task_blockers(id,task_id,on_kind,on_id,reason,created_at) VALUES ('b1',?,'owner','ayman','sign it','x')",
            (t["a"],),
        )
    return c, t


async def test_a_project_card_says_waiting_for_you_or_needs_an_owner(hub):
    c, _ = await projects(hub)
    rows = (await c.get("/dashboard/fragments/directives")).text
    one = rows[rows.index('data-id="p1"') : rows.index("</button>", rows.index('data-id="p1"'))]
    two = rows[rows.index('data-id="p2"') : rows.index("</button>", rows.index('data-id="p2"'))]
    assert "waiting for you" in one and "needs an owner" not in one
    assert "needs an owner" in two and "waiting for you" not in two
    assert "<img" not in rows


async def test_the_pipeline_filters_by_project_and_names_it(hub):
    c, t = await projects(hub)
    every = await frag(c)
    assert "<img" not in every and '<small class="w-in">Ship it</small>' in every
    one = await frag(c, "?project=p1")
    assert "card a" in one and "card b" not in one and "card solo" not in one
    none = await frag(c, "?project=none")
    assert "card a<" not in none and "card b" in none and "card solo" in none
    assert "card b" in await frag(c, "?project=gone")  # a project that is not there: all of them


async def test_a_task_of_no_team_belongs_to_its_assignee(hub):
    c, t = await projects(hub)
    h = await frag(c)
    assert 'name="team" value="agent:w1"' in h and 'name="team" value="agent:ayman"' in h
    assert 'name="team" value="none"' not in h  # nobody's: none here
    mine = await frag(c, "?team=agent:w1")
    assert "card solo" in mine and "card b" not in mine


async def test_cards_of_a_team_can_be_dragged_and_others_not(hub):
    c, t = await projects(hub)
    h = await frag(c, "?fold=0")
    h = h[h.index('<div class="t-lboard') :]  # the board's cards, not the list's rows
    card = lambda k: h[h.index(f'data-task="{t[k]}"') :].split(">", 1)[0]  # noqa: E731
    assert (
        'draggable="true"' in card("b")
        and 'data-tid="real1"' in card("b")
        and "data-moves=" in card("b")
    )
    assert "draggable" not in card("solo")


async def test_one_panel_for_the_drawer_and_the_popup(hub):
    c, t = await projects(hub)
    drawer = (await c.get(f"/dashboard/work/loose/{t['a']}")).text
    popup = (await c.get(f"/dashboard/work/tasks/{t['a']}")).text
    for page in (drawer, popup):
        assert 'data-qa="task-status"' in page and 'data-qa="task-reassign"' in page
        assert "Ship it" in page and "2027-01-05" in page and "Blocked on Ayman" in page
    solo = (await c.get(f"/dashboard/work/loose/{t['solo']}")).text
    assert 'data-qa="task-status"' not in solo and "LOOSE TASK" in solo and "No project" in solo


async def test_project_and_deadline_are_edited_through_w2s_functions(hub, monkeypatch):
    from types import SimpleNamespace

    from hub.console import teams_router
    from hub.rooms.errors import HubError
    from tests.console.test_console import HX

    c, t = await projects(hub)
    monkeypatch.setattr(teams_router, "_setters", lambda: None)
    assert 'data-qa="task-project"' not in (await c.get(f"/dashboard/work/loose/{t['a']}")).text

    calls = []

    async def ok(db, state, ctx, task_id, value):
        calls.append((task_id, value))
        return {"id": "NEWID" if value is None else task_id, "note": "Handed to w1."}

    async def no(db, state, ctx, task_id, value):
        raise HubError(422, "that date is in the past")

    monkeypatch.setattr(
        teams_router, "_setters", lambda: SimpleNamespace(set_task_project=ok, set_task_due=no)
    )
    panel = (await c.get(f"/dashboard/work/loose/{t['a']}")).text
    assert 'data-qa="task-project"' in panel and 'value="2027-01-05"' in panel
    url = f"/dashboard/work/tasks/{t['a']}/"
    r = await c.post(url + "project", data={"project_id": ""}, headers=HX)
    assert (
        r.status_code == 200 and r.json()["note"] == "Handed to w1." and calls == [(t["a"], None)]
    )
    r = await c.post(url + "due", data={"due_at": "2020-01-01"}, headers=HX)
    assert r.status_code == 422 and "that date is in the past" in r.text
    assert (await c.post(url + "project", data={})).status_code in (400, 403)  # no CSRF header


async def test_a_task_of_no_team_gets_status_and_who(hub, monkeypatch):
    from types import SimpleNamespace

    from hub.console import teams_router
    from tests.console.test_console import HX
    from tests.delivery.conftest import add_message

    c, t = await projects(hub)
    monkeypatch.setattr(teams_router, "_setters", lambda: None)
    db = hub.app.state.db
    mine, _ = await add_message(hub, "ayman", body="my own errand", kind="task", task=True)
    url = f"/dashboard/work/loose/{mine}"
    panel = (await c.get(url)).text
    assert 'data-qa="loose-status"' in panel and 'value="canceled"' in panel
    assert 'value="completed"' not in panel and "can only be canceled" in panel
    assert 'data-qa="loose-who"' not in panel

    post = f"/dashboard/work/tasks/{mine}/"
    r = await c.post(post + "status", data={"state": "completed"}, headers=HX)
    assert r.status_code == 409 and "take it up first" in r.text  # the service's own rule and words
    assert (await c.post(post + "status", data={"state": "canceled"})).status_code in (400, 403)
    r = await c.post(
        f"/dashboard/work/tasks/{t['a']}/status", data={"state": "canceled"}, headers=HX
    )
    assert r.status_code == 409  # a team's task is not changed this way
    r = await c.post(post + "status", data={"state": "canceled"}, headers=HX)
    assert r.status_code == 200, r.text
    assert (await db.fetchone("SELECT state FROM tasks WHERE message_id=?", (mine,)))[
        "state"
    ] == "canceled"
    assert 'data-qa="loose-status"' not in (await c.get(url)).text

    calls = []

    async def hold(db_, state, ctx, task_id, who):
        calls.append((task_id, who))
        return {"id": "NEWID", "note": "w1 has it."}

    monkeypatch.setattr(teams_router, "_setters", lambda: SimpleNamespace(set_task_holder=hold))
    other, _ = await add_message(hub, "ayman", body="second errand", kind="task", task=True)
    assert 'data-qa="loose-who"' in (await c.get(f"/dashboard/work/loose/{other}")).text
    r = await c.post(f"/dashboard/work/tasks/{other}/holder", data={"agent_id": "w1"}, headers=HX)
    assert r.json()["moved_to"] == "NEWID" and calls == [(other, "w1")]


async def test_who_for_real_through_w2s_holder(hub):
    from tests.console.test_console import HX
    from tests.delivery.conftest import add_message

    c, t = await projects(hub)
    db = hub.app.state.db
    mine, _ = await add_message(hub, "ayman", body="an errand", kind="task", task=True)
    async with db.write() as w:
        await w.execute("UPDATE tasks SET title='an errand' WHERE message_id=?", (mine,))
    assert 'data-qa="loose-who"' in (await c.get(f"/dashboard/work/loose/{mine}")).text
    r = await c.post(f"/dashboard/work/tasks/{mine}/holder", data={"agent_id": "w1"}, headers=HX)
    assert r.status_code == 200, r.text
    new = r.json()["moved_to"] or mine
    assert (await db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (new,)))[
        "assignee_id"
    ] == "w1"

    await db.fetchone("SELECT 1")
    async with db.write() as w:
        await w.execute(
            "UPDATE tasks SET state='working', title='card b' WHERE message_id=?", (t["b"],)
        )  # as the pipeline makes it
    panel = (await c.get(f"/dashboard/work/loose/{t['b']}")).text
    assert "Outside the team" in panel and '<option value="ayman"' in panel
    r = await c.post(
        f"/dashboard/work/tasks/{t['b']}/reassign", data={"assignee": "ayman"}, headers=HX
    )
    assert r.status_code == 200, r.text
    new = r.json()["moved_to"]
    assert (
        new
        and (await db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (new,)))[
            "assignee_id"
        ]
        == "ayman"
    )
    assert (await db.fetchone("SELECT state FROM tasks WHERE message_id=?", (t["b"],)))[
        "state"
    ] == "canceled"


@pytest.mark.parametrize(
    "day", ["2027-01-15", "2027-07-15", "2026-12-31"], ids=["winter", "summer", "year-end"]
)
async def test_the_deadline_field_shows_the_day_given_and_saving_it_changes_nothing(hub, day):
    from tests.console.test_console import HX

    c, t = await projects(hub)
    db = hub.app.state.db
    url = f"/dashboard/work/tasks/{t['b']}/due"
    field = lambda page: page[page.index('name="due_at" value="') + 21 :][:10]  # noqa: E731

    async def stored():
        return (await db.fetchone("SELECT due_at FROM tasks WHERE message_id=?", (t["b"],)))[
            "due_at"
        ]

    r = await c.post(url, data={"due_at": day}, headers=HX)
    assert r.status_code == 200, r.text
    first = await stored()
    assert field((await c.get(f"/dashboard/work/loose/{t['b']}")).text) == day
    assert (await c.post(url, data={"due_at": day}, headers=HX)).status_code == 200
    assert await stored() == first
    for old in (day, f"{day}T18:30:00.000Z"):  # an old bare date; a time of that day
        async with db.write() as w:
            await w.execute("UPDATE tasks SET due_at=? WHERE message_id=?", (old, t["b"]))
        assert field((await c.get(f"/dashboard/work/loose/{t['b']}")).text) == day
        await c.post(url, data={"due_at": day}, headers=HX)
        assert await stored() == old


async def test_nobody_is_preselected_and_a_finished_projects_tasks_can_be_filtered(hub):
    from tests.delivery.conftest import add_message

    c, t = await projects(hub)
    mine, _ = await add_message(hub, "ayman", body="nobody has this", kind="task", task=True)
    panel = (await c.get(f"/dashboard/work/loose/{mine}")).text
    who = panel[panel.index('data-qa="loose-who"') :]
    assert '<option value="" selected disabled>choose</option>' in who[: who.index("</form>")]
    async with hub.app.state.db.write() as w:
        await w.execute("UPDATE goals SET status='done' WHERE id='p1'")
    h = await frag(c)
    assert '<option value="p1">Ship it</option>' in h
    one = await frag(c, "?project=p1")
    assert "card a" in one and "card b" not in one
