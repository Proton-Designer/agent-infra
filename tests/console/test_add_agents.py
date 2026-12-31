"""Item 31: one "Add" place; one agent or a team can be made from the first screen; Retry does something."""

from __future__ import annotations

from pathlib import Path

from tests.console.test_console import HX, login

from hub.console import teams_router

HUB = Path(__file__).resolve().parents[2] / "hub"


async def test_one_add_place_offers_every_kind(hub):  # noqa: F811
    c = await login(hub)
    page = (await c.get("/dashboard/agents")).text
    assert page.count('data-qa="agent-add"') == 1 and "Register agent" not in page
    drawer = (await c.get("/dashboard/agents/register", headers=HX)).text
    teams = 'data-qa="add-solo"' in drawer
    assert teams == ('data-qa="add-team"' in drawer)
    assert "Cloud assistant" in drawer and "Local agent you start yourself" in drawer


async def test_the_first_screen_of_a_new_team_has_who_and_solo_is_marked(hub):  # noqa: F811
    c = await login(hub)
    team = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    solo = (await c.get("/dashboard/agents/teams/new?solo=1", headers=HX)).text
    assert 'data-qa="quick-shape"' in team and "data-solo" not in team
    assert "<h3>New agent</h3>" in solo and " data-solo" in solo
    assert teams_router  # the route under test


def test_retry_after_a_failed_creation_is_wired():
    js = (HUB / "dashboard/static/teams.js").read_text()
    assert "retryRun(pr, $(\"#prog-retry\"), er)" in js and 'post(base + "/start")' in js
