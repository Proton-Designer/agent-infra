"""TASK-196 console: the team card and the team page show Working / Idle / Paused (+ reason, resume time) / Stopped, with a tooltip,
and the page explains the statuses."""

from __future__ import annotations

import pytest

from tests.console.test_console import fake_probe, login
from tests.console.test_teams_db import make_team

pytestmark = pytest.mark.asyncio


async def _set(hub, status):
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status=? WHERE id='real1'", (status,))


async def _states(hub, states, pause=None):
    r = await hub.client.put(
        "/v1/teams/real1/member-state",
        headers=hub.h(hub.admin),
        json={"host": "mini", "members": states, "pause": pause},
    )
    assert r.status_code == 200, r.text


async def test_card_and_team_page_show_what_the_team_is_really_doing(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    team = await hub.client.get("/v1/teams/real1", headers=hub.h(hub.admin))
    ids = [m["agent_id"] for m in team.json()["members"]]
    await _set(hub, "running")
    grid = lambda: c.get("/dashboard/fragments/teams-grid")  # noqa: E731
    await _states(hub, [{"agent_id": i, "state": "idle", "ctx_pct": 1} for i in ids])
    h = (await grid()).text
    assert (
        ">Idle<" in h and ">Running<" not in h and "nobody is working" in h
    )  # the pill's tooltip says what Idle means
    await _states(hub, [{"agent_id": ids[0], "state": "busy", "ctx_pct": 1}])
    assert ">Working<" in (await grid()).text
    page = (await c.get("/dashboard/agents/teams/real1")).text
    assert ">Working<" in page and "What the statuses mean" in page
    await _set(hub, "paused")
    await _states(
        hub,
        [{"agent_id": i, "state": "paused", "ctx_pct": 1} for i in ids],
        {"reason": "usage 95% of the 5-hour limit", "resume_at": 1800000000},
    )
    h = (await grid()).text
    assert "Paused" in h and "usage 95%" in h and "resumes at" in h
    await _set(hub, "stopped")
    assert ">Stopped<" in (await grid()).text
