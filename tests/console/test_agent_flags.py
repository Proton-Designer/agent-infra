"""TASK-212b: anything not normal about an agent shows on the card's status line, not only in Details."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hub.console.agents import flags_of
from hub.mcp import tool_lists
from tests.console.test_agents import agents_page, card_of, seed

NOW_OK = {
    "expired": False,
    "token": True,
    "identity_lost": False,
    "team_status": "running",
    "wake": None,
    "wake_age_s": None,
}


def labels(**kw):
    return [f["label"] for f in flags_of(**{**NOW_OK, **kw})]


def test_normal_states_have_no_flag_and_each_abnormal_one_has_its_own() -> None:
    assert (
        labels() == []
        and labels(wake=True, wake_age_s=5) == []
        and labels(team_status="idle") == []
    )
    assert labels(expired=True, token=False) == ["expired"]  # said once, not also "no token"
    assert labels(token=False) == ["no token"]
    assert labels(identity_lost=True) == ["needs attention"]
    assert [labels(team_status=s) for s in ("paused", "stopped", "failed")] == [
        ["team paused"],
        ["team stopped"],
        ["team failed"],
    ]
    assert labels(wake=False, wake_age_s=60) == ["wake failed"]
    assert (
        labels(wake=False, wake_age_s=3 * 86400) == []
    )  # an old failure does not mark the card for ever
    assert labels(expired=True, identity_lost=True, team_status="paused") == [
        "expired",
        "needs attention",
        "team paused",
    ]


@pytest.mark.asyncio
async def test_the_card_and_the_popup_show_them(hub) -> None:
    await seed(hub, "old-1")
    await seed(hub, "fine-2")
    await seed(hub, "gone-3", status="offline")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at='2026-01-01T00:00:00.000Z' WHERE id='old-1'")
        await c.execute(
            "UPDATE tokens SET revoked_at='2026-01-01T00:00:00.000Z' WHERE agent_id='gone-3'"
        )
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('blue','Blue','mini','paused','2026-11-26T00:00:00Z','2026-11-26T00:00:00Z')"
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('blue','gone-3','Eng','sonnet','2026-11-26T00:00:00Z')"
        )
        await c.execute(
            "INSERT INTO team_member_state(team_id, agent_id, state, identity, reported_at) VALUES ('blue','gone-3','idle','lost','2026-11-26T00:00:00Z')"
        )
    client = await agents_page(hub)
    html = (await client.get("/dashboard/agents")).text
    old, fine, gone = (card_of(html, n) for n in ("old-1", "fine-2", "gone-3"))
    line = old.split("ac-status")[1].split("</div>")[0]
    assert ">expired</span>" in line
    assert "ac-flag" not in fine
    line = gone.split("ac-status")[1].split("</div>")[0]
    assert (
        "no token +2</span>" in line
        and "offline" in line
        and "needs attention" in line
        and "team paused" in line
    )  # all in the title
    pop = (await client.get("/dashboard/agents/gone-3/drawer")).text
    assert (
        pop.count(">needs attention</span>") == 1
        and ">team paused</span>" in pop
        and "<dt>Attention</dt>" in pop
    )


@pytest.mark.asyncio
async def test_a_connector_that_can_renew_its_token_is_not_flagged(hub) -> None:
    await seed(hub, "cloud-1", tier="public", kind="chatgpt", machine="", status="offline")
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tokens SET revoked_at='2026-01-01T00:00:00.000Z' WHERE agent_id='cloud-1'"
        )
        await c.execute(
            "INSERT INTO oauth_refresh(id, hash, family, agent_id, client_id, resource, created_at, expires_at)"
            " VALUES ('r1','h1','f','cloud-1','cl','res','2026-01-01T00:00:00.000Z','2099-01-01T00:00:00.000Z')"
        )
    who: Any = SimpleNamespace(
        agent_id="cloud-1"
    )  # it has asked for the tools, so its list is no reason for a flag either
    await tool_lists.answered(
        hub.app.state, who, await hub.app.state.mcp.offer("chatgpt", "public")
    )
    client = await agents_page(hub)
    assert "ac-flag" not in card_of((await client.get("/dashboard/agents")).text, "cloud-1")
    async with hub.db.write() as c:
        await c.execute("UPDATE oauth_refresh SET revoked_at='2026-01-02T00:00:00.000Z'")
    card = card_of((await client.get("/dashboard/agents")).text, "cloud-1")
    assert ">Disconnected: reconnect in ChatGPT</span>" in card


@pytest.mark.guard
def test_the_side_panel_header_matches_the_panel_padding() -> None:
    css = (Path(__file__).resolve().parents[2] / "hub/dashboard/static/agents.css").read_text()
    assert (
        "padding:12px 14px" in css
        and ".drawer:not(:empty) .drawer-head { margin:-12px -14px 8px;" in css
    )
