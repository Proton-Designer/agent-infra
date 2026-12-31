"""TEAM-ACCOUNT: the New team form asks which Claude account the team runs on; a stopped team can change it from its page."""

import json
import re

import pytest

from hub.console import teams_data as td
from tests.console.test_console import HX, fake_probe, login
from tests.console.test_teams_db import MEMBERS

pytestmark = pytest.mark.asyncio


async def signed_in(hub):
    hub.app.state.console_probe = fake_probe()
    hub.app.state.settings.plan_accounts = ["main=@first", "claude-b=@second"]
    return await login(hub)


async def create(c, slug, **pol):
    return await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": slug, "name": slug.upper(), "color": "teal", "purpose": "only for this test", "host": "mini",
            "home_dir": f"/Users/someone/dev/{slug}", "members": json.dumps(MEMBERS), "policies": json.dumps(pol),
        },
    )  # fmt: skip


async def account_of(hub, slug):
    row = await hub.db.fetchone("SELECT policies FROM teams WHERE id=?", (slug,))
    return json.loads(row["policies"])["claude_account"]


async def test_the_form_offers_every_account_with_the_window_it_opens_in(hub):
    c = await signed_in(hub)
    form = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    offered = re.findall(r'name="pol_claude_account" value="([^"]+)"[^>]*data-name="([^"]+)"( checked)?', form)  # fmt: skip
    assert offered == [("main", "@first", " checked"), ("claude-b", "@second", "")]
    assert "opens in Ghostty" in form and "opens in Terminal" in form
    # one account: nothing to choose, nothing asked
    hub.app.state.settings.plan_accounts = ["main=@first"]
    form = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    assert "pol_claude_account" not in form


async def test_the_choice_reaches_the_team_and_no_choice_is_the_first_account(hub):
    c = await signed_in(hub)
    assert (await create(c, "acc1", claude_account="claude-b")).status_code == 200
    assert (await create(c, "acc2")).status_code == 200
    assert [await account_of(hub, s) for s in ("acc1", "acc2")] == ["claude-b", "main"]
    assert "Claude account: <b>@second</b>" in (await c.get("/dashboard/agents/teams/acc1")).text


async def test_an_account_the_hub_does_not_know_is_refused(hub):
    c = await signed_in(hub)
    for bad in ("claude-c", "../x", "/etc"):
        r = await create(c, "acc3", claude_account=bad)
        assert r.status_code == 422 and "not set up" in r.text
    assert await hub.db.fetchone("SELECT 1 FROM teams WHERE id='acc3'") is None


async def test_only_a_stopped_team_changes_account_and_the_page_says_so(hub):
    c = await signed_in(hub)
    await create(c, "acc4")
    to = "/dashboard/agents/teams/acc4/account?to=claude-b"
    async with hub.db.write() as w:  # as the host reports it
        await w.execute("UPDATE provision_runs SET state='succeeded'")
        await w.execute("UPDATE teams SET status='running' WHERE id='acc4'")
    page = (await c.get("/dashboard/fragments/teams/acc4/controls")).text
    assert "stop the team to change it" in page and "Switch to" not in page
    r = await c.post(to, headers=HX)
    assert r.status_code == 422 and "stop the team first" in r.text
    assert await account_of(hub, "acc4") == "main"
    async with hub.db.write() as w:
        await w.execute("UPDATE teams SET status='stopped' WHERE id='acc4'")
    assert "Switch to @second" in (await c.get("/dashboard/fragments/teams/acc4/controls")).text
    # a Start under way comes up on the account it had: the switch waits for it
    assert (await c.post("/dashboard/agents/teams/acc4/start", headers=HX)).status_code == 200
    r = await c.post(to, headers=HX)
    assert r.status_code == 409 and "still in progress" in r.text
    assert await account_of(hub, "acc4") == "main"
    async with hub.db.write() as w:
        await w.execute("UPDATE provision_runs SET state='succeeded'")
        await w.execute("UPDATE teams SET status='stopped' WHERE id='acc4'")
    r = await c.post(to, headers=HX)
    assert r.status_code == 200 and "Claude account: <b>@second</b>" in r.text
    run = await hub.db.fetchone("SELECT action FROM provision_runs ORDER BY rowid DESC LIMIT 1")
    assert run["action"] == "edit"  # the host is told: its launch files are written again
    assert await account_of(hub, "acc4") == "claude-b"
    r = await c.post("/dashboard/agents/teams/acc4/account?to=claude-c", headers=HX)
    assert r.status_code == 422


async def test_another_policy_change_of_a_running_team_is_not_an_account_change(hub):
    c = await signed_in(hub)
    await create(c, "acc5", claude_account="claude-b")
    from hub.teams import service as svc

    out = svc.normalize_policies({"max_busy": 2}, {**svc.DEFAULT_POLICIES, "claude_account": "claude-b"})  # fmt: skip
    assert out["claude_account"] == "claude-b"
    old = {k: v for k, v in svc.DEFAULT_POLICIES.items() if k != "claude_account"}
    assert "claude_account" not in svc.normalize_policies({"max_busy": 2}, old)  # an older team


async def test_a_demo_source_has_no_account_to_change(hub):
    c = await signed_in(hub)
    hub.app.state.teams = td.FixtureTeams()
    assert (await c.get("/dashboard/agents/teams/kg2")).status_code == 200
    r = await c.post("/dashboard/agents/teams/kg2/account?to=claude-b", headers=HX)
    assert r.status_code == 503
