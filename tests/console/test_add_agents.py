"""Item 31: one "Add" place; one agent is a team of one."""

from __future__ import annotations

from tests.console.test_console import HX, login
from tests.teams.conftest import hub  # noqa: F401
from tests.teams.test_team_controls import host, running_team, runs


async def test_one_add_place_offers_every_kind(hub):  # noqa: F811
    c = await login(hub)
    page = (await c.get("/dashboard/agents")).text
    assert page.count('data-qa="agent-add"') == 1 and "Register agent" not in page
    drawer = (await c.get("/dashboard/agents/register", headers=HX)).text
    assert ("data-add-solo" in drawer) == ('data-qa="add-team"' in drawer)
    assert "Cloud assistant" in drawer and "Local agent you start yourself" in drawer


async def test_needs_repair_names_the_fault_and_offers_one_button(hub):  # noqa: F811
    t, c = await running_team(hub)
    page = (await c.get("/dashboard/agents")).text
    assert 'data-qa="repairs"' in page and "No window of it is reporting." in page
    assert "/dashboard/agents/teams/kg2/member/resume?node=kg2-engineer-1" in page
    r = await c.post("/dashboard/agents/teams/kg2/member/stop?node=kg2-engineer-1", headers=HX)
    assert r.status_code == 200
    await host(t, (await runs(t))[-1][0])
    page = (await c.get("/dashboard/agents")).text
    assert "You stopped it." in page and "Start again" in page and "Stopped by you (1)" in page
    faults = page.split('data-qa="repairs"')[1].split('data-qa="stopped-by-you"')[0]
    assert "You stopped it." not in faults  # stopped on purpose is no fault
    lead = next(x for x in faults.split('data-qa="repair-row"')[1:] if "kg2-lead-1" in x)
    assert "Open team" in lead and "Retire" not in lead
    await c.post("/dashboard/agents/teams/kg2/stop", headers=HX)
    await host(t, (await runs(t))[-1][0])
    assert 'data-qa="repairs"' not in (await c.get("/dashboard/agents")).text  # down on purpose
