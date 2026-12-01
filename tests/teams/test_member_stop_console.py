# ruff: noqa: F811
"""TEAMS-MEMBER-STOP (hub side): Stop / Resume of ONE member from its card is a run of its own (options.member), the team's status never
changes, the card shows Stopped from the finished run, and a failed run leaves the member as it was."""

from __future__ import annotations

import json

import pytest

from tests.console.test_console import HX
from tests.teams.conftest import hub  # noqa: F401
from tests.teams.test_team_controls import host, running_team, runs

pytestmark = pytest.mark.asyncio
WHO = "kg2-engineer-1"
DRAWER = f"/dashboard/agents/teams/kg2/members/{WHO}"


async def member(c, action: str, who: str = WHO):
    return await c.post(f"/dashboard/agents/teams/kg2/member/{action}?node={who}", headers=HX)


async def status(t) -> str:
    return (await t.call("owner", "GET", "/v1/teams/kg2")).json()["status"]


async def test_stop_and_resume_one_member_keep_the_team_status_and_show_on_the_card(hub):
    t, c = await running_team(hub)
    assert 'data-qa="member-stop"' in (await c.get(DRAWER)).text
    r = await member(c, "stop")
    assert "Stopping a member…" in r.text and "every 1s" in r.text
    run, action = (await runs(t))[-1]
    assert action == "member_stop"
    head = await hub.db.fetchone(
        "SELECT detail FROM provision_runs WHERE run_id=? AND step='_run' AND state='requested'",
        (run,),
    )
    assert json.loads(head["detail"])["options"] == {"member": WHO}  # reaches the host
    assert (await member(c, "resume")).status_code == 409  # one run at a time
    await host(t, run)
    assert await status(t) == "running"  # the team is as it was
    card = (await c.get(DRAWER)).text
    assert 'data-qa="member-resume"' in card and 'data-qa="member-stop"' not in card
    assert (
        'data-qa="member-stop"' in (await c.get(DRAWER.replace(WHO, "kg2-lead-1"))).text
    )  # others
    await member(c, "resume")
    await host(t, (await runs(t))[-1][0])
    card = (await c.get(DRAWER)).text
    assert 'data-qa="member-stop"' in card and 'data-qa="member-resume"' not in card


async def test_a_failed_member_stop_leaves_it_running_and_the_team_running(hub):
    t, c = await running_team(hub)
    await member(c, "stop")
    await host(t, (await runs(t))[-1][0], "failed", [("member_stop", "failed", "still running")])
    assert await status(t) == "running"  # NOT failed: it is still up
    assert 'data-qa="member-stop"' in (await c.get(DRAWER)).text
    assert (
        "The last member_stop failed"
        in (await c.get("/dashboard/fragments/teams/kg2/controls")).text
    )


async def test_a_team_start_brings_every_stopped_member_back_on_the_card(hub):
    t, c = await running_team(hub)
    await member(c, "stop")
    await host(t, (await runs(t))[-1][0])
    await c.post("/dashboard/agents/teams/kg2/stop", headers=HX)
    await host(t, (await runs(t))[-1][0])
    assert await status(t) == "stopped"
    assert (
        await member(c, "stop", "kg2-lead-1")
    ).status_code == 422  # a stopped team has no live members
    await c.post("/dashboard/agents/teams/kg2/start", headers=HX)
    await host(t, (await runs(t))[-1][0])
    assert 'data-qa="member-stop"' in (await c.get(DRAWER)).text  # no longer "stopped by you"


async def test_an_unknown_member_or_action_is_refused(hub):
    _, c = await running_team(hub)
    assert (await member(c, "stop", "nobody")).status_code == 404
    assert (await member(c, "explode")).status_code == 404
