"""TASK-193 console: no fake '0 of 0 · 100%' (On time), '-' for an average that has nothing real, 'no tasks yet' for an empty directive."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.console.test_console import fake_probe, login
from tests.console.test_teams_db import make_team
from tests.teams.test_migration_stats_files import _done, iso

pytestmark = pytest.mark.asyncio


async def test_on_time_says_no_due_dates_and_never_100_percent_of_nothing(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    h = (await c.get("/dashboard/fragments/work/teams/real1/stats")).text
    assert "No due dates" in h and "Set a due date on a task or the directive" in h
    assert "0 of 0" not in h and "100%" not in h
    assert "AVG TIME TO FINISH" in h and "<b>-</b>" in h  # nothing finished that counts
    cards = (await c.get("/dashboard/fragments/teams-health")).text  # the Work card
    assert "No due dates" in cards and "On time 0 of 0" not in cards
    now = datetime.now(UTC)
    await _done(
        hub,
        "real1",
        1,
        done_at=iso(now - timedelta(hours=2)),
        claimed_at=iso(now - timedelta(days=1)),
        due=iso(now),
    )
    h = (await c.get("/dashboard/fragments/work/teams/real1/stats")).text
    assert (
        "<b>1 of 1</b>" in h and "100%" in h and "No due dates" not in h
    )  # real data keeps its numbers
    assert "<b>22 h</b>" in h  # claimed 22 h before it finished: hours, not "-" and not "0.9 d"
    assert "On time 1 of 1" in (await c.get("/dashboard/fragments/teams-health")).text


async def test_an_empty_directive_says_no_tasks_yet_and_a_linked_task_counts(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    r = await hub.client.post(
        "/v1/directives",
        headers=hub.h(hub.admin),
        json={"title": "Build it", "definition_of_done": "x", "assign": {"team_id": "real1"}},
    )
    assert r.status_code == 201, r.text
    h = (await c.get("/dashboard/fragments/directives")).text
    assert "no tasks yet" in h and "0 of 0" not in h
    t = await hub.client.post(
        "/v1/teams/real1/tasks", headers=hub.h(hub.admin), json={"title": "first task"}
    )
    assert t.status_code == 201 and t.json()["directive_id"] == r.json()["id"]  # auto-linked
    h = (await c.get("/dashboard/fragments/directives")).text
    assert "0 of 1 done" in h and "no tasks yet" not in h


async def test_a_real_five_minute_average_is_shown_in_minutes_not_a_dash(hub):
    from hub.console.teams_db import avg_label

    assert [avg_label(x) for x in (None, 5, 300, 3599, 3600, 19800, 86400, 194400)] == [
        "",
        "1 min",
        "5 min",
        "60 min",
        "1 h",
        "5.5 h",
        "1 d",
        "2.2 d",
    ]
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    now = datetime.now(UTC)
    await _done(
        hub,
        "real1",
        7,
        done_at=iso(now - timedelta(hours=1)),
        claimed_at=iso(now - timedelta(hours=1, minutes=5)),
    )
    h = (await c.get("/dashboard/fragments/work/teams/real1/stats")).text
    assert "<b>5 min</b>" in h and "<b>-</b>" not in h
