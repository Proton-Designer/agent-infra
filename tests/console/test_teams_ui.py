"""TASK-152: the agent-teams console (teams grid, hierarchy, New team wizard, Directives, team page, pipeline). Driven by the fixture
source; a hub without the teams service keeps the classic pages (nothing invented)."""

from __future__ import annotations

import json

import pytest

from hub.console import teams_data as td
from tests.console.test_channels import FakeBridge  # noqa: F401
from tests.console.test_console import HX, client, fake_probe, login

pytestmark = pytest.mark.asyncio


async def fx(hub):
    hub.app.state.console_probe = fake_probe()
    hub.app.state.teams = td.FixtureTeams()
    return await login(hub)


async def test_without_the_teams_service_the_classic_pages_stay_and_nothing_is_invented(hub):
    hub.app.state.console_probe = fake_probe()
    hub.app.state.teams = (
        td.EmptyTeams()
    )  # a hub without the teams service (the default now is the real one)
    c = await login(hub)
    agents = (await c.get("/dashboard/agents")).text
    assert "+ New team" not in agents and "Knowledge Graph" not in agents
    work = (await c.get("/dashboard/work")).text
    assert (
        "New project" in work and "New goal" not in work
    )  # the old goals board is retired (TASK-162)
    assert (await c.get("/dashboard/work/board")).status_code == 303
    assert (await c.get("/dashboard/fragments/teams-grid")).text.count("Knowledge Graph") == 0
    r = await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": "x1",
            "color": "blue",
            "host": "mini",
            "home_dir": "~/dev/x1",
            "members": "[]",
        },
    )
    assert r.status_code == 503


async def test_agents_tab_teams_grid_hierarchy_and_everyone(hub):
    c = await fx(hub)
    page = (await c.get("/dashboard/agents")).text
    assert (
        'data-qa="agent-add"' in page
        and 'class="eyebrow">TEAM' not in page  # item 12: the top bar and the tab name the page
        and "+ New team" in page
        and 'id="teams-region"' in page
        and "Everyone" in page
        and all(
            n in page
            for n in ("Knowledge Graph 2.0", "Jarvis Voice", "Agent Hub Platform", "Research Desk")
        )
    )  # header, and (CONSOLE-TAB-GLITCH) the teams grid comes with the page
    grid = (await c.get("/dashboard/fragments/teams-grid")).text
    for name in ("Knowledge Graph 2.0", "Jarvis Voice", "Agent Hub Platform", "Research Desk"):
        assert name in grid
    assert (
        "Running" in grid
        and "Paused" in grid
        and "Failed" in grid
        and "busy" in grid
        and "context high" in grid
        and "newteam" in grid
    )
    team = (await c.get("/dashboard/agents/teams/kg2")).text
    assert (
        "Hierarchy" in team
        and "kg2-lead-1" not in ""
        and 'hx-get="/dashboard/fragments/teams/kg2/hierarchy"' in team
    )
    org = (await c.get("/dashboard/fragments/teams/kg2/hierarchy")).text
    assert (
        org.count("t-node") >= 5
        and "Chief of staff" in org
        and "kg2-eng-2" in org
        and "opus" in org
        and "compacting" in org
    )
    assert (
        org.index("kg2-lead-1") < org.index("kg2-mgr-1") < org.index("kg2-eng-1")
    )  # parents before children
    assert (await c.get("/dashboard/agents/teams/nope")).status_code == 404
    assert (await c.get("/dashboard/agents/teams/../x")).status_code in (404, 422)


async def test_policies_read_as_sentences_not_raw_values(hub):
    c = await fx(hub)
    page = (await c.get("/dashboard/agents/teams/kg2")).text
    for words in (
        "Compacts at 55% of context",
        "Checkpoint, then compact",
        "Pauses at 95% of the 5-hour limit, resumes after reset",
        "Bypass with the safety gate",
        "Desktop control: off",
        "Reports to Ayman",
        "Quiet 11 PM\u20137 AM",
    ):
        assert words in page, words
    assert "bypass_gate" not in page and "23:00-07:00" not in page
    lines = dict(
        td.describe_policies(
            {"compaction_lead": "50", "compaction_members": "70", "usage_monitor": "off"}
        )
    )
    assert lines["Compaction"] == "Lead compacts at 50% of context, members at 70%"
    assert lines["Usage"] == "No usage pause"


async def test_member_drawer_shows_role_model_and_reports_and_404s_for_strangers(hub):
    c = await fx(hub)
    d = await c.get("/dashboard/agents/teams/kg2/members/kg2-mgr-1")
    assert d.status_code == 200
    assert (
        "Graph manager" in d.text and "Chief of staff" in d.text and "Renderer engineer" in d.text
    )
    assert (await c.get("/dashboard/agents/teams/kg2/members/nobody")).status_code == 404
    assert (await c.get("/dashboard/agents/teams/nope/members/kg2-mgr-1")).status_code == 404
    assert "/members/kg2-mgr-1" in (await c.get("/dashboard/fragments/teams/kg2/hierarchy")).text


async def test_team_controls_are_csrf_checked_and_move_the_status(hub):
    c = await fx(hub)
    assert (
        await c.post("/dashboard/agents/teams/platform/resume")
    ).status_code == 403  # no HX header
    r = await c.post("/dashboard/agents/teams/platform/resume", headers=HX)
    assert r.status_code == 200 and "Running" in r.text and "Pause" in r.text
    assert "Paused" in (await c.post("/dashboard/agents/teams/platform/pause", headers=HX)).text
    assert (await c.post("/dashboard/agents/teams/platform/explode", headers=HX)).status_code == 422


async def test_new_team_wizard_validates_then_provisions_with_live_steps(hub):
    c = await fx(hub)
    w = (await c.get("/dashboard/agents/teams/new")).text
    assert (
        w.count('data-pane="') == 5
        and "Hierarchy" in w
        and "coming later" in w
        and 'name="pol_compaction_lead"' in w
    )
    base = {
        "slug": "newco",
        "name": "New Co",
        "color": "teal",
        "purpose": "builds the new company",
        "focus": "",
        "host": "mini",
        "home_dir": "~/dev/newco",
        "policies": "{}",
        "members": json.dumps(
            [
                {"role_title": "Lead", "role_key": "lead", "parent": None, "model": "opus"},
                {"role_title": "Engineer", "role_key": "engineer", "parent": 0, "model": "sonnet"},
            ]
        ),
    }
    for bad, why in (
        ({"slug": "KG2"}, "name"),
        ({"slug": "kg2"}, "already exists"),
        ({"color": "plaid"}, "color"),
        ({"host": "cloud"}, "host"),
        ({"home_dir": "/etc/passwd"}, "directory"),
        ({"home_dir": "~/dev/../../etc"}, "directory"),
        ({"members": "[]"}, "hierarchy"),
        (
            {
                "members": json.dumps(
                    [
                        {"role_title": "A", "parent": None, "model": "opus"},
                        {"role_title": "B", "parent": None, "model": "opus"},
                    ]
                )
            },
            "exactly one lead",
        ),
        ({"members": json.dumps([{"role_title": "A", "parent": None, "model": "gpt"}])}, "model"),
        ({"members": "not json"}, "could not be read"),
        ({"purpose": "  New   team "}, "what this team is for"),
        ({"first_job": "Read the plan", "first_done": " "}, "when the first job is done"),
    ):
        r = await c.post("/dashboard/agents/teams", headers=HX, data={**base, **bad})
        assert r.status_code == 422 and why in r.text, (bad, r.text)
    assert (
        "newco" not in (await c.get("/dashboard/fragments/teams-grid")).text
    )  # a refused create changes nothing
    r = await c.post("/dashboard/agents/teams", headers=HX, data=base)
    assert (
        r.status_code == 200
        and 'data-run="run' in r.text
        and r.text.count("data-state=") == 6
        and "Validate" in r.text
    )
    assert "Provisioning" in (await c.get("/dashboard/fragments/teams-grid")).text
    run_id = r.text.split('data-run="')[1].split('"')[0]
    done = None
    async with c.stream(
        "GET", f"/dashboard/agents/teams/runs/{run_id}/stream"
    ) as s:  # the progress stream ends when the last step is done
        async for line in s.aiter_lines():
            if line.startswith("data:"):
                done = json.loads(line[5:])
    assert done and done["i"] == 6 and all(x["state"] == "done" for x in done["steps"])
    assert (await c.get("/dashboard/fragments/teams/newco/hierarchy")).status_code == 200
    team = await hub.app.state.teams.team("newco")
    assert (
        team["status"] == "running"
        and [m["role_key"] for m in team["members"]] == ["lead", "engineer"]
        and team["members"][1]["parent_agent_id"] == "newco-lead-1"
    )


async def test_directives_page_filters_rows_overdue_and_new_directive_validation(hub):
    c = await fx(hub)
    page = (await c.get("/dashboard/work")).text
    assert (
        'data-qa="work-directives"' in page
        and 'class="eyebrow">WORK' not in page  # item 12: one name for the page
        and "Projects" in page
        and "New project" in page
        and 'id="drows"' in page
        and "t-skel" in page
    )
    health = (await c.get("/dashboard/fragments/teams-health")).text
    assert "On track" in health and "late" in health and "Open team" in health
    rows = (await c.get("/dashboard/fragments/directives")).text
    assert (
        "Ship the hierarchical Brain view" in rows
        and "days overdue" in rows
        and "#1" in rows
        and "Fix the 3D label glitching" not in rows
    )  # active only
    assert (
        "Fix the 3D label glitching"
        in (await c.get("/dashboard/fragments/directives?status=completed")).text
    )
    assert (
        "Playbooks for Notes"
        in (await c.get("/dashboard/fragments/directives?status=all&team=jarvis")).text
    )
    assert (
        "Playbooks" not in (await c.get("/dashboard/fragments/directives?team=kg2")).text
        and "No active projects" in (await c.get("/dashboard/fragments/directives?q=zzz")).text
    )
    d = (await c.get("/dashboard/work/directives/d1")).text
    assert (
        "<h4>Goal</h4>" in d
        and "<h4>Tasks</h4>" in d
        and "Label fader hysteresis tuning" in d
        and "<h4>Activity</h4>" in d
    )
    assert (await c.get("/dashboard/work/directives/nope")).status_code == 404
    nd = (await c.get("/dashboard/work/directives/new")).text
    assert (
        "Agents" in nd
        and "Agent teams" in nd
        and "People" not in nd
        and "Definition of done" in nd
        and "in queue" in nd
        and "t-drop" in nd
    )
    ok = {
        "scope": "people",
        "title": "Write the runbook",
        "done": "Runbook merged",
        "due": "2026-12-01",
        "details": "d",
        "assignees": ["jarvis-eng-1"],
    }
    for bad, why in (
        ({"title": ""}, "a title"),
        ({"done": " "}, "definition of done"),
        ({"assignees": []}, "someone to assign"),
        ({"due": "tomorrow"}, "deadline"),
        ({"scope": "team", "assignees": ["nope"]}, "unknown team"),
    ):
        r = await c.post("/dashboard/work/directives", headers=HX, data={**ok, **bad})
        assert r.status_code == 422 and why in r.text, (bad, r.text)
    assert (await c.post("/dashboard/work/directives", data=ok)).status_code == 403
    r = await c.post("/dashboard/work/directives", headers=HX, data=ok)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "Write the runbook" in (await c.get("/dashboard/fragments/directives")).text
    r = await c.post(
        "/dashboard/work/directives",
        headers=HX,
        data={**ok, "scope": "team", "title": "Team one", "assignees": ["kg2"]},
    )
    assert "Team one" in (await c.get("/dashboard/fragments/directives?team=kg2")).text


async def test_team_page_stats_pipeline_blocked_review_and_moves(hub):
    c = await fx(hub)
    page = (await c.get("/dashboard/work/teams/kg2")).text
    assert (
        "Knowledge Graph 2.0" in page
        and "New team project" in page
        and "Edit team" in page
        and "blockdlg" in page
    )
    st = (await c.get("/dashboard/fragments/work/teams/kg2/stats")).text
    assert (
        "ON TIME" in st
        and "FINISHED" in st
        and "AVG TIME TO FINISH" in st
        and "CAPACITY" in st
        and "<svg" in st
        and st.count("<rect") == 8
    )
    pipe = (await c.get("/dashboard/fragments/work/teams/kg2/pipeline")).text
    for col in ("Backlog", "In progress", "Blocked", "Review", "Complete"):
        assert col in pipe
    assert (
        "blocked on Ayman" in pipe
        and "blocked on plat-eng-1" in pipe
        and "2 blocked" in pipe
        and "finished · Show" in pipe
        and 'draggable="true"' in pipe
    )
    assert (
        "Label fader"
        not in (await c.get("/dashboard/fragments/work/teams/kg2/pipeline?who=kg2-eng-2")).text
    )
    assert (
        "Label fader" in (await c.get("/dashboard/fragments/work/teams/kg2/pipeline?who=open")).text
    )
    assert (
        "Real-GPU pan check"
        in (await c.get("/dashboard/fragments/work/teams/kg2/pipeline?who=mine")).text
    )  # blocked on Ayman
    for part in ("directives", "discussion", "files", "agents"):
        assert (await c.get(f"/dashboard/fragments/work/teams/kg2/{part}")).status_code == 200
    assert (await c.get("/dashboard/fragments/work/teams/kg2/bogus")).status_code == 404
    mv = lambda t, **f: c.post(f"/dashboard/work/teams/kg2/tasks/{t}/move", headers=HX, data=f)  # noqa: E731
    assert (await mv("t3", stage="complete")).status_code == 422  # backlog: not a legal jump
    assert (await mv("t3", stage="in_progress")).json()[
        "stage"
    ] == "in_progress"  # backlog -> in progress
    r = await mv("t3", stage="blocked")
    assert r.status_code == 422 and "who it is blocked on" in r.text  # blocked needs a blocker
    assert (
        await mv(
            "t3", stage="blocked", on_kind="agent", on_id="kg2-mgr-1", reason="needs a decision"
        )
    ).status_code == 200
    assert (
        "blocked on kg2-mgr-1" in (await c.get("/dashboard/fragments/work/teams/kg2/pipeline")).text
    )
    assert (
        await mv("t3", stage="in_progress")
    ).status_code == 200  # unblocked: the blocker is gone
    assert (await mv("t3", stage="review")).status_code == 200 and (
        await mv("t3", stage="complete")
    ).status_code == 200
    assert (await mv("t3", stage="backlog")).status_code == 422
    assert (await mv("nope", stage="review")).status_code == 404
    other = await c.post(
        "/dashboard/work/teams/platform/tasks/t3/move", headers=HX, data={"stage": "review"}
    )
    assert other.status_code == 404  # t3 belongs to kg2: another team's URL cannot move it
    assert (
        await c.post("/dashboard/work/teams/kg2/tasks/t3/move", data={"stage": "review"})
    ).status_code == 403
    assert (
        await c.post("/dashboard/work/teams/kg2/tasks", headers=HX, data={"title": " "})
    ).status_code == 422
    assert (
        await c.post(
            "/dashboard/work/teams/kg2/tasks", headers=HX, data={"title": "Add a unit test"}
        )
    ).status_code == 200
    assert "Add a unit test" in (await c.get("/dashboard/fragments/work/teams/kg2/pipeline")).text
    r = await c.post(
        "/dashboard/work/teams/kg2/discussion", headers=HX, data={"text": "<b>hi</b> team"}
    )
    assert (
        "&lt;b&gt;hi&lt;/b&gt; team" in r.text and "<b>hi</b>" not in r.text
    )  # text, never markup
    assert (
        await c.post("/dashboard/work/teams/kg2/discussion", headers=HX, data={"text": " "})
    ).status_code == 422


async def test_needs_you_lists_blockers_on_ayman_and_unblocking_clears_them(hub):
    c = await fx(hub)
    frag = (await c.get("/dashboard/fragments/needs-you")).text
    assert (
        "Needs you" in frag
        and "Real-GPU pan check" in frag
        and "headed Chrome" in frag
        and "/dashboard/work/teams/kg2#task-t4" in frag
    )
    await c.post(
        "/dashboard/work/teams/kg2/tasks/t4/move", headers=HX, data={"stage": "in_progress"}
    )
    assert (await c.get("/dashboard/fragments/needs-you")).text.strip() == ""


async def test_live_updates_publish_bus_events_and_the_stream_is_owner_only(hub):
    c = await fx(hub)
    src = hub.app.state.teams
    q = src.bus.subscribe()
    await c.post(
        "/dashboard/work/teams/kg2/tasks/t3/move", headers=HX, data={"stage": "in_progress"}
    )
    assert q.get_nowait() == {"kind": "task", "team": "kg2", "id": "t3"}
    await c.post("/dashboard/agents/teams/platform/resume", headers=HX)
    assert q.get_nowait()["kind"] == "team"
    anon = client(hub.app)
    assert (await anon.get("/dashboard/teams/stream")).status_code in (401, 303)


async def test_pages_are_owner_only(hub):
    hub.app.state.teams = td.FixtureTeams()
    anon = client(hub.app)
    for path in (
        "/dashboard/agents/teams/kg2",
        "/dashboard/work/teams/kg2",
        "/dashboard/fragments/teams-grid",
        "/dashboard/work/directives/d1",
        "/dashboard/agents/teams/new",
    ):
        assert (await anon.get(path)).status_code in (303, 401), path


async def test_ctx_bars_use_classes_not_inline_styles_and_file_links_are_http_only(hub):
    c = await fx(hub)
    for url in ("/dashboard/fragments/teams/kg2/hierarchy", "/dashboard/work/teams/kg2"):
        assert (
            'style="' not in (await c.get(url)).text
        )  # the console CSP blocks inline style attributes
    assert 'class="w40"' in (await c.get("/dashboard/fragments/teams/kg2/hierarchy")).text
    hub.app.state.teams.db["links"]["kg2"] = [{"label": "evil", "url": "javascript:alert(1)"}]
    files = (await c.get("/dashboard/fragments/work/teams/kg2/files")).text
    assert 'href="javascript' not in files


async def test_a_slow_live_reader_gets_a_resync_instead_of_going_silent():
    bus = td.Bus()
    q = bus.subscribe()
    for i in range(300):
        bus.publish(kind="task", id=str(i))
    assert q in bus.subs  # still subscribed
    seen = []
    while not q.empty():
        seen.append(q.get_nowait())
    assert any(e["kind"] == "resync" for e in seen)
