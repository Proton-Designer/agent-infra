"""TASK-178: Home v2 (status board): tiles from real data, one System panel with plain labels, greeting by hour, no item shown twice,
nav order, quiet Chat badge, the Home badge counts the Needs-you list (not the old inbox)."""

from __future__ import annotations

from datetime import datetime

import pytest

from hub.console import home
from tests.console.test_calm import dm
from tests.console.test_console import fake_probe, login
from tests.console.test_home import NOW, build, owner

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("hour", "word"),
    [
        (0, "Good morning"),
        (11, "Good morning"),
        (12, "Good afternoon"),
        (17, "Good afternoon"),
        (18, "Good evening"),
        (23, "Good evening"),
    ],
)
def test_greeting_follows_the_hour(hour, word):
    assert home.greeting(datetime(2026, 11, 24, hour, 5)) == word


async def test_tiles_count_the_same_things_the_lists_show(hub):
    await dm(hub, "lead-a", 2)
    await dm(hub, "lead-b", 1)
    d = await build(hub)
    t = d["tiles"]
    assert t["needs"]["n"] == len(d["needs"]["items"]) == 2 and t["needs"]["sub"].startswith(
        "oldest "
    )
    assert t["teams"]["n"] == len(d["teams"]) and t["agents"]["n"] == d["online_count"]
    assert t["system"]["n"] == len(d["health"]) == d["system"]["n"]
    keys = [i["key"] for i in d["needs"]["items"]]
    assert len(keys) == len(set(keys))  # nothing appears twice


async def test_no_needs_means_a_calm_tile(hub):
    d = await build(hub)
    assert d["tiles"]["needs"] == {"n": 0, "sub": "all clear", "href": "#needs"}
    assert d["greeting"] == home.greeting(NOW.astimezone(home._zone(hub.app.state)))


async def test_teams_tile_says_all_running_or_n_blocked():
    def tile(teams):
        return home.tiles([], teams, 0, {"n": 0, "healthy": 4})["teams"]

    run = {"status": "running"}
    assert tile([run, run])["sub"] == "all running"
    assert tile([run])["sub"] == "running"
    blocked = tile([run, {"status": "paused"}])
    assert blocked["sub"] == "1 blocked" and blocked["bad"]
    assert tile([])["sub"] == "none yet"


async def test_system_panel_groups_problems_and_uses_plain_labels(hub):
    hub.app.state.console_probe = fake_probe(neo4j=False, **{"brain-indexer": True})
    bar = await home.svc.status_bar(hub.db, hub.app.state, "ayman")
    sy = bar["system"]
    assert [g["title"] for g in sy["groups"]] == ["Core services", "Safety", "Bridges"]
    labels = {r["label"] for g in sy["groups"] for r in g["rows"]}
    assert {"Hub (messaging)", "Brain graph", "Brain indexer (Drive sync)", "Last backup"} <= labels
    assert not any(
        k in labels for k in ("neo4j", "brain-indexer", "hub-node", "dod")
    )  # never raw codes
    assert any(
        p["title"] == "Brain graph" and p["text"] == "the knowledge graph is down"
        for p in sy["problems"]
    )
    assert sy["n"] == len(sy["problems"]) and sy["healthy"] >= 1


async def test_chrome_shows_one_pill_the_new_nav_order_and_quiet_badges(hub):
    hub.app.state.console_probe = fake_probe(neo4j=False, **{"brain-indexer": True})
    await dm(hub, "lead-a", 3)
    c = await login(hub)
    html = (await c.get("/dashboard")).text
    nav = html.split('<nav class="nav"')[1].split("</nav>")[0]
    order = [
        nav.index(f"<span>{n}</span>")
        for n in ("Home", "Work", "Chat", "Agents", "Brain", "Security", "Setup")
    ]
    assert order == sorted(order)
    tab = html.split('<nav class="tabbar"')[1].split("</nav>")[0]
    assert tab.index("Home") < tab.index("Work") < tab.index("Chat") < tab.index("Agents")
    assert "System · " in html and 'class="chip' not in html and "&#9873;" not in html
    assert (
        'class="badge-n" id="nav-needs" title="needs you">1<' in nav
    )  # one agent waiting = ONE (not the old inbox count)
    assert (
        'class="badge-n quiet" title="unread messages">3<' in nav
    )  # unread DMs moved to the Chat item
    # no pause control or "running" pill in the sidebar or the phone sheet: Security's card is the only one
    assert "Pause all sends" not in html and 'id="pause"' not in html and "pause-row" not in html


async def test_the_pill_is_green_when_nothing_is_wrong(hub):
    hub.app.state.console_probe = fake_probe(neo4j=True, **{"brain-indexer": True})
    c = await login(hub)
    bar = (await c.get("/dashboard/fragments/statusbar")).text
    sy = (await home.svc.status_bar(hub.db, hub.app.state, owner().agent_id))["system"]
    if not sy["problems"]:
        assert "All systems OK" in bar
    else:
        assert f"System · {sy['n']} need" in bar
