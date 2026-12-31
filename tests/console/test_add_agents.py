"""Item 31: one "Add" place; one agent is a team of one."""

from __future__ import annotations

from tests.console.test_console import HX, login


async def test_one_add_place_offers_every_kind(hub):  # noqa: F811
    c = await login(hub)
    page = (await c.get("/dashboard/agents")).text
    assert page.count('data-qa="agent-add"') == 1 and "Register agent" not in page
    drawer = (await c.get("/dashboard/agents/register", headers=HX)).text
    assert ("data-add-solo" in drawer) == ('data-qa="add-team"' in drawer)
    assert "Cloud assistant" in drawer and "Local agent you start yourself" in drawer
