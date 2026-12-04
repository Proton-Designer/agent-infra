"""TASK-195 console: the task popup partial (details, timeline, escaping, only what is present), the clickable card, and the structured
directive panel (sections, tasks grouped by stage that open the same popup, latest 5 activity)."""

from __future__ import annotations

import re

import pytest

from tests.console.test_console import HX, fake_probe, login
from tests.console.test_teams_db import make_team

pytestmark = pytest.mark.asyncio


async def seed(hub, assignee=None):
    r = await hub.client.post(
        "/v1/directives",
        headers=hub.h(hub.admin),
        json={
            "title": "Build it",
            "definition_of_done": "Ship <b>it</b>",
            "assign": {"team_id": "real1"},
        },
    )
    assert r.status_code == 201, r.text
    did = r.json()["id"]
    t = await hub.client.post(
        "/v1/teams/real1/tasks",
        headers=hub.h(hub.admin),
        json={
            "title": "Wire <i>it</i>",
            "details": "line one\n\n<script>alert(1)</script>\nline three",
            "priority": "high",
            "assignee": assignee,
        },
    )
    assert t.status_code == 201, t.text
    return did, t.json()["id"]


async def test_the_card_opens_the_popup_and_the_partial_shows_what_exists(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    did, tid = await seed(hub)
    board = (await c.get("/dashboard/fragments/work/teams/real1/pipeline")).text
    assert f'data-task-popup="/dashboard/agents/teams/real1/tasks/{tid}"' in board
    h = (await c.get(f"/dashboard/agents/teams/real1/tasks/{tid}")).text
    assert "Wire &lt;i&gt;it&lt;/i&gt;" in h and "<i>it</i>" not in h  # untrusted title escaped
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in h and "<script>" not in h
    assert "Details" in h and "line three" in h and "Backlog" in h and "high" in h
    assert "Build it" in h and f"/dashboard/work/directives/{did}" in h  # directive link
    assert "Created" in h and "ago" in h and "title=" in h  # relative, exact on hover
    assert (
        "Started" not in h and "Completed" not in h and "Due" not in h and "Latest note" not in h
    )  # only what is present
    assert "Blocked on" not in h
    assert (await c.get(f"/dashboard/work/tasks/{tid}")).status_code == 200
    assert (await c.get("/dashboard/work/tasks/nope")).status_code == 404
    assert (await c.get(f"/dashboard/agents/teams/other/tasks/{tid}")).status_code == 404


async def test_the_timeline_follows_the_stage_moves_and_shows_the_latest_note(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    await hub.make("real1-engineer-1", scopes=["hub:read", "hub:send", "hub:tasks"])
    _, tid = await seed(hub, "real1-engineer-1")
    for stage, extra in (("in_progress", {}), ("review", {"note": "ready for eng3"})):
        r = await c.post(
            f"/dashboard/work/teams/real1/tasks/{tid}/move",
            headers=HX,
            data={"stage": stage, **extra},
        )
        assert r.status_code == 200, r.text
    h = (await c.get(f"/dashboard/agents/teams/real1/tasks/{tid}")).text
    assert "Review" in h and "Started" in h and "Last change" in h and "Completed" not in h
    r = await c.post(
        f"/dashboard/work/teams/real1/tasks/{tid}/move", headers=HX, data={"stage": "complete"}
    )
    assert r.status_code == 200, r.text
    h = (await c.get(f"/dashboard/agents/teams/real1/tasks/{tid}")).text
    assert "Completed" in h and h.count("Created") == 1


async def test_the_directive_panel_is_sectioned_and_task_rows_open_the_popup(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    did, tid = await seed(hub)
    h = (await c.get(f"/dashboard/work/directives/{did}")).text
    heads = re.findall(r"<h4>([^<]+)</h4>", h)
    assert heads == ["Goal", "Details", "Tasks", "Activity"]
    assert "0 of 1 done" in h and 'role="progressbar"' in h
    assert "Ship &lt;b&gt;it&lt;/b&gt;" in h and "<b>it</b>" not in h
    assert "No due date" in h and "Owner" in h and "Created" in h
    assert "Backlog" in h and f'data-task-popup="/dashboard/work/tasks/{tid}"' in h
    assert (
        "Definition of done" not in h
        and "Linked pipeline tasks" not in h
        and "Assigned to" not in h
    )  # no repeated old blocks
    assert h.count("Wire &lt;i&gt;it&lt;/i&gt;") == 1  # the task title appears once


async def test_a_directive_without_tasks_says_so_and_activity_is_capped_at_five(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    r = await hub.client.post(
        "/v1/directives",
        headers=hub.h(hub.admin),
        json={"title": "Empty one", "definition_of_done": "x", "assign": {"team_id": "real1"}},
    )
    did = r.json()["id"]
    for i in range(7):
        p = await hub.client.patch(
            f"/v1/directives/{did}", headers=hub.h(hub.admin), json={"details": f"d{i}"}
        )
        assert p.status_code == 200, p.text
    h = (await c.get(f"/dashboard/work/directives/{did}")).text
    assert "No tasks yet." in h and 'role="progressbar"' not in h
    act = h.split("<h4>Activity</h4>")[1]
    assert act.count("small") <= 5


async def test_pause_cancel_and_edit_are_one_row_and_their_forms_open_below_it(hub):
    """DIRECTIVE-BUTTONS: Edit used to wrap onto its own line (two <details> in different containers); now the three controls are siblings
    in one grid row and Cancel / Edit open a full-width panel below it."""
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    did, _ = await seed(hub)
    h = (await c.get(f"/dashboard/work/directives/{did}")).text
    row = re.search(r'<div class="dmanage">(.*?)</div>\n<div class="dpanel"', h, re.S)
    assert row, "the three controls sit in one .dmanage row"
    cells = re.findall(
        r"<form |<button type=\"button\" class=\"btn\" data-dpanel=\"([^\"]+)\"", row.group(1)
    )
    assert cells == [
        "",
        f"dp-cancel-{did}",
        f"dp-edit-{did}",
    ]  # Pause (a form), then the two openers
    for pid in (f"dp-cancel-{did}", f"dp-edit-{did}"):
        assert re.search(
            rf'<div class="dpanel" id="{pid}" hidden><form', h
        )  # closed, outside the row, full width
    assert "<details><summary" not in h.split("Manage this directive")[1]
