"""UI-POLISH (Ayman 2026-11-28): the team page's spacing and short member names, the structured agent drawer, and no pause control
in the sidebar."""

from __future__ import annotations

import html
import json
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
    # the drawn org chart (teams.js) reads the same short name from data-tree
    found = re.search(r'data-tree="([^"]*)"', hier)
    assert found
    tree = json.loads(html.unescape(found[1]))
    assert {(m["id"], m["role_title"]) for m in tree} >= {
        ("real1-engineer-1", "Engineer 1"),
        ("real1-lead-1", "Lead"),
    }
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
    page = (await c.get("/dashboard/agents/real1-engineer-1/drawer")).text
    assert re.search(r'<h3 id="tp-title">Engineer 1</h3>', page)
    sub = re.search(r'<p class="ad-sub muted">(.*?)</p>', page, re.S)
    assert sub and "real1-engineer-1 · Claude Code" in sub[1]
    assert 'aria-label="Refresh"' in page and "#os-refresh" in page and "data-tp-close" in page
    titles = re.findall(r'<section class="dc"[^>]*><h4>([^<]*)', page)
    assert {"Identity", "Roles", "Token", "Sent", "Audit", "Owner actions"} <= {
        t.strip() for t in titles
    }
    # a held role is a chip with a remove button; the others are suggested
    assert "reviewer@" in page and 'aria-label="Remove the role reviewer"' in page
    assert '<option value="scribe">' in page and '<option value="reviewer">' not in page
    assert "Give role" in page and "Rotate token" in page and "Revoke agent" in page
    assert 'style="' not in page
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
    page = (await c.get("/dashboard/agents/mallory/drawer")).text
    assert '<h3 id="tp-title">Ayman (mallory)</h3>' in page


@pytest.mark.parametrize(
    "path", ["/dashboard", "/dashboard/agents", "/dashboard/security", "/dashboard/rules"]
)
async def test_no_page_has_a_pause_control_in_the_sidebar(hub, path):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    for paused in (False, True):
        if paused:
            await c.post("/dashboard/pause", headers=HX)
        page = (await c.get(path)).text
        side = page.split('<div class="side-foot">')[1].split("</aside>")[0]
        assert (
            "/dashboard/pause" not in side
            and "/dashboard/resume" not in side
            and "running" not in side
        )
        assert "pause-row" not in page


async def test_directives_page_tasks_heading_pipeline_first_and_card_rows(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    page = (await c.get("/dashboard/work")).text
    assert 'data-view="board"' in page  # the default; a saved choice still wins (loose.js)
    frag = (await c.get("/dashboard/fragments/loose-tasks")).text
    assert re.search(r'<h3 class="sub">Tasks <span', frag) and "Loose tasks <span" not in frag
    switch = frag.split('id="loose-view">')[1].split("</div>")[0]
    assert re.findall(r'value="(\w+)"( checked)?><span>(\w+)<', switch) == [
        ("board", " checked", "Pipeline"),
        ("list", "", "List"),
    ]
    js = (await c.get("/dashboard/static/loose.js")).text
    assert 'load() || "board"' in js
    css = (await c.get("/dashboard/static/teams.css")).text
    assert (
        ".t-card.drow { padding:12px 16px; margin-bottom:10px; background:var(--t-card); border:1px solid"
        in css
    )
    assert ".seg label > span { display:block;" in css


async def test_the_paused_alerts_open_the_security_pause_card(hub):
    """eng2 review: the alert pointed at the removed sidebar button, so "Open" did nothing."""
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await c.post("/dashboard/pause", headers=HX)
    for path in ("/dashboard/fragments/home", "/dashboard/fragments/needs"):
        frag = (await c.get(path)).text
        assert "The hub is paused" in frag, path
        assert 'href="/dashboard/security#pause-tile"' in frag and 'href="#pause"' not in frag, path
    security = (await c.get("/dashboard/security")).text
    assert 'id="pause-tile"' in security and "Resume sends" in security
