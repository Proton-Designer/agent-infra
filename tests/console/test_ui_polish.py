"""UI-POLISH (Ayman 2026-11-28): the team page's spacing and short member names, the structured agent drawer, and no pause control
in the sidebar."""

from __future__ import annotations

import re

import pytest

from hub.agents.service import create_permanent
from hub.messages import roles
from tests.console.test_console import HX, fake_probe, login
from tests.console.test_teams_db import make_team

pytestmark = pytest.mark.asyncio


async def agent(hub, agent_id, name):
    await create_permanent(
        hub.db,
        None,
        id=agent_id,
        kind="claude_code",
        tier="local",
        scopes=["hub:read"],
        display_name=name,
    )


async def console(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    await agent(hub, "real1-engineer-1", "Engineer 1 (Real One)")
    return c


async def test_the_team_chart_shows_the_name_alone_with_the_id_on_hover(hub):
    c = await console(hub)
    hier = (await c.get("/dashboard/fragments/teams/real1/hierarchy")).text
    assert '<b title="real1-engineer-1">Engineer 1</b>' in hier
    assert "(Real One)" not in hier and "Engineer · real1-engineer-1" in hier  # the id line stays
    page = (await c.get("/dashboard/agents/teams/real1")).text
    assert 'class="t-page t-gapped ' in page  # the container spaces the panels
    css = (await c.get("/dashboard/static/teams.css")).text
    assert ".t-page.t-gapped { display:flex; flex-direction:column; gap:14px; }" in css


async def test_the_agent_drawer_is_structured_and_keeps_every_field_and_action(hub, monkeypatch):
    monkeypatch.setattr(roles, "ON", True)
    c = await console(hub)
    await roles.grant_as(hub.db, "ayman", "reviewer", "real1-engineer-1")
    await agent(hub, "other", "Other")
    await roles.grant_as(hub.db, "ayman", "scribe", "other")
    html = (await c.get("/dashboard/agents/real1-engineer-1/drawer")).text
    assert re.search(r'<h3 id="tp-title">Engineer 1</h3>', html)
    sub = re.search(r'<p class="ad-sub muted">(.*?)</p>', html, re.S)
    assert sub and "real1-engineer-1 · Claude Code" in sub[1]
    assert 'aria-label="Refresh"' in html and "#os-refresh" in html and "data-tp-close" in html
    titles = re.findall(r'<section class="dc"[^>]*><h4>([^<]*)', html)
    assert {"Identity", "Roles", "Token", "Sent", "Audit", "Owner actions"} <= {
        t.strip() for t in titles
    }
    # a held role is a chip with a remove button; the others are suggested
    assert "reviewer@" in html and 'aria-label="Remove the role reviewer"' in html
    assert '<option value="scribe">' in html and '<option value="reviewer">' not in html
    assert "Give role" in html and "Rotate token" in html and "Revoke agent" in html
    assert 'style="' not in html
    # the other tab has the same header
    rules = (await c.get("/dashboard/agents/real1-engineer-1/rules")).text
    assert (
        '<h3 id="tp-title">Engineer 1</h3>' in rules and "real1-engineer-1 · Claude Code" in rules
    )
    # giving and removing still work from the new markup
    url = "/dashboard/agents/real1-engineer-1/roles"
    assert "scribe@" in (await c.post(url, data={"role": "scribe"}, headers=HX)).text
    assert (
        "scribe@"
        not in (await c.post(url, data={"role": "scribe", "remove": "1"}, headers=HX)).text.split(
            "<datalist"
        )[0]
    )


async def test_a_name_that_reads_as_another_identity_keeps_its_id_in_the_header(hub):
    c = await console(hub)
    await agent(hub, "mallory", "Ayman")
    html = (await c.get("/dashboard/agents/mallory/drawer")).text
    assert '<h3 id="tp-title">Ayman (mallory)</h3>' in html


@pytest.mark.parametrize(
    "path", ["/dashboard", "/dashboard/agents", "/dashboard/security", "/dashboard/rules"]
)
async def test_no_page_has_a_pause_control_in_the_sidebar(hub, path):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    for paused in (False, True):
        if paused:
            await c.post("/dashboard/pause", headers=HX)
        html = (await c.get(path)).text
        side = html.split('<div class="side-foot">')[1].split("</aside>")[0]
        assert (
            "/dashboard/pause" not in side
            and "/dashboard/resume" not in side
            and "running" not in side
        )
        assert "pause-row" not in html
