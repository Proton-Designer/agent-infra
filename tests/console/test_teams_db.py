"""TASK-152c: the console on the REAL teams service (hub/teams/*), no fixtures: wizard -> team, directives, the pipeline through its stages
(block on Ayman -> Needs you -> unblock), discussion, live events, and the policy mapping. Everything goes through the console's own routes."""

from __future__ import annotations

import json
import re

import pytest

from hub.console.teams_db import flat_policies, nested_policies
from hub.teams import common as cm
from tests.console.test_console import HX, fake_probe, login

pytestmark = pytest.mark.asyncio

MEMBERS = [
    {"role_key": "lead", "role_title": "Lead", "parent": None, "model": "opus", "effort": "high"},
    {
        "role_key": "engineer",
        "role_title": "Engineer",
        "parent": 0,
        "model": "sonnet",
        "effort": "high",
    },
]


async def make_team(c, slug="real1", name="Real One"):
    r = await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": slug,
            "name": name,
            "color": "teal",
            "purpose": "prove the real service",
            "host": "mini",
            "home_dir": f"/Users/someone/dev/{slug}",
            "members": json.dumps(MEMBERS),
            "policies": json.dumps({"compaction_lead": "60", "usage_monitor": "92"}),
        },
    )
    assert r.status_code == 200, r.text
    return r


async def test_wizard_creates_a_real_team_in_provisioning_with_a_run(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    r = await make_team(c)
    assert 'data-run="' in r.text and "validate" in r.text and "kickoff" in r.text
    grid = (await c.get("/dashboard/fragments/teams-grid")).text
    assert "Real One" in grid and "Provisioning" in grid
    page = (await c.get("/dashboard/agents/teams/real1")).text
    assert "Real One" in page
    hier = (await c.get("/dashboard/fragments/teams/real1/hierarchy")).text
    assert "real1-lead-1" in hier and "real1-engineer-1" in hier
    row = await hub.db.fetchone("SELECT policies, status FROM teams WHERE id='real1'")
    pol = json.loads(row["policies"])
    assert row["status"] == "provisioning" and pol["compaction_lead"]["percent"] == 60
    assert pol["usage_monitor"]["percent"] == 92


async def test_wizard_refusals_come_back_as_readable_text(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    r = await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": "bad1",
            "name": "Bad",
            "color": "teal",
            "purpose": "only for this test",
            "host": "mini",
            "home_dir": "relative/dir",
            "members": json.dumps(MEMBERS),
        },
    )
    assert r.status_code == 422 and "home_dir" in r.text
    assert (await make_team(c)).status_code == 200
    again = await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": "real1",
            "name": "Other",
            "color": "teal",
            "purpose": "only for this test",
            "host": "mini",
            "home_dir": "/Users/someone/dev/other",
            "members": json.dumps(MEMBERS),
        },
    )
    assert again.status_code == 422 and "taken" in again.text


async def test_directives_and_pipeline_through_the_stages_with_blocker_and_needs_you(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    # the engine would create the identities; the console only needs the agents to exist for assignment
    await hub.make("real1-engineer-1", scopes=["hub:read", "hub:send", "hub:tasks"])
    d = await c.post(
        "/dashboard/work/directives",
        headers=HX,
        data={
            "scope": "team",
            "title": "Ship it",
            "done": "merged",
            "due": "2031-01-31",
            "assignees": ["real1"],
        },
    )
    assert d.status_code == 200 and d.json()["ok"] is True
    rows = (await c.get("/dashboard/fragments/directives")).text
    assert "Ship it" in rows and "Real One" in rows
    drawer = (await c.get(f"/dashboard/work/directives/{d.json()['id']}")).text
    assert "merged" in drawer
    assert (
        await c.post(
            "/dashboard/work/directives",
            headers=HX,
            data={"scope": "team", "title": "x", "done": "d", "assignees": ["nope"]},
        )
    ).status_code in (404, 422)
    # pipeline
    add = await c.post(
        "/dashboard/work/teams/real1/tasks",
        headers=HX,
        data={"title": "First task", "assignee": "real1-engineer-1"},
    )
    assert add.status_code == 200, add.text
    pipe = (await c.get("/dashboard/fragments/work/teams/real1/pipeline")).text
    assert "First task" in pipe
    tid = pipe.split('data-task="')[1].split('"')[0]

    async def mv(stage, **extra):
        return await c.post(
            f"/dashboard/work/teams/real1/tasks/{tid}/move",
            headers=HX,
            data={"stage": stage, **extra},
        )

    assert (await mv("in_progress")).status_code == 200
    assert (await mv("blocked")).status_code == 422  # who + why are required
    blocked = await mv(
        "blocked", on_kind="owner", on_id="ayman", reason="needs the real prod snapshot"
    )
    assert blocked.status_code == 200, blocked.text
    needs = (await c.get("/dashboard/fragments/needs-you")).text
    assert "First task" in needs and "needs the real prod snapshot" in needs
    assert (
        "blocked on Ayman" in (await c.get("/dashboard/fragments/work/teams/real1/pipeline")).text
    )
    assert (await mv("in_progress")).status_code == 200  # unblock
    assert "First task" not in (await c.get("/dashboard/fragments/needs-you")).text
    assert (await mv("review")).status_code == 200 and (await mv("complete")).status_code == 200
    assert (await mv("backlog")).status_code == 422  # complete is final
    assert (
        await c.post(
            "/dashboard/work/teams/nope/tasks/x/move", headers=HX, data={"stage": "review"}
        )
    ).status_code == 404
    stats = (await c.get("/dashboard/fragments/work/teams/real1/stats")).text
    assert "Finished" in stats or "FINISHED" in stats.upper()


async def test_a_task_of_another_team_cannot_be_moved_through_this_teams_url(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c, "alpha1", "Alpha One")
    await make_team(c, "beta1", "Beta One")
    await c.post("/dashboard/work/teams/alpha1/tasks", headers=HX, data={"title": "Alpha task"})
    pipe = (await c.get("/dashboard/fragments/work/teams/alpha1/pipeline")).text
    tid = pipe.split('data-task="')[1].split('"')[0]
    r = await c.post(
        f"/dashboard/work/teams/beta1/tasks/{tid}/move", headers=HX, data={"stage": "in_progress"}
    )
    assert r.status_code == 404


async def test_discussion_posts_to_the_team_room_and_lifecycle_creates_a_run(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    # the room is created with the team; the owner is auto-joined to post
    r = await c.post(
        "/dashboard/work/teams/real1/discussion", headers=HX, data={"text": "hello team"}
    )
    assert r.status_code == 200, r.text
    assert "hello team" in (await c.get("/dashboard/fragments/work/teams/real1/discussion")).text
    # a never-provisioned team can be stopped at once; an illegal move is a readable 422
    assert "Stopped" in (await c.post("/dashboard/agents/teams/real1/stop", headers=HX)).text
    bad = await c.post("/dashboard/agents/teams/real1/pause", headers=HX)
    assert bad.status_code == 422


async def test_live_bus_adapter_turns_service_events_into_region_refreshes(hub):
    from hub.console.teams_db import RealBus

    bus = RealBus()
    q = bus.subscribe()
    cm.BUS.publish("task.stage", {"task_id": "T1", "team_id": "x"})
    cm.BUS.publish("directive.updated", {"directive_id": "D1", "team_id": None})
    cm.BUS.publish("team.updated", {"team_id": "x"})
    assert (await q.get())["kind"] == "task"
    assert (await q.get())["kind"] == "directive"
    assert (await q.get())["kind"] == "team"
    bus.unsubscribe(q)
    assert not cm.BUS._subs


async def test_policy_mapping_round_trips_the_contract_shape():
    nested = {
        "compaction_lead": {"mode": "percent", "percent": 55},
        "compaction_members": {"mode": "lead"},
        "compaction_mode": "checkpoint_compact",
        "usage_monitor": {"enabled": True, "percent": 95},
        "weekly_guard": {"enabled": False, "percent": 90},
        "permission_mode": "bypass_gate",
        "desktop_control": {"allowed_roles": []},
        "max_busy": None,
        "reports_to": {"kind": "owner", "team_id": None},
        "quiet_hours": {"start": "23:00", "end": "07:00"},
        "hard_stop": None,
    }
    flat = flat_policies(nested)
    assert flat["compaction_lead"] == "55" and flat["compaction_members"] == "lead"
    assert flat["usage_monitor"] == "95" and flat["weekly_guard"] == "off"
    assert flat["desktop"] == "denied" and flat["quiet_hours"] == "23:00-07:00"
    back = nested_policies(
        {"compaction_lead": "60", "usage_monitor": "off", "permission": "accept_edits"}
    )
    assert back["compaction_lead"] == {"mode": "percent", "percent": 60}
    assert back["usage_monitor"]["enabled"] is False and back["permission_mode"] == "accept_edits"
    assert (
        nested_policies({"compaction_lead": "999"}) == {}
    )  # out of range: left to the service default


async def test_wizard_directory_choices_and_host_state_come_from_the_machine_not_a_static_list(
    hub, tmp_path, monkeypatch
):
    from pathlib import Path

    (tmp_path / "dev" / "proj-a").mkdir(parents=True)
    (tmp_path / "dev" / ".hidden").mkdir()
    (tmp_path / "dev" / "a file.txt").write_text("x")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    opts = (await c.get("/dashboard/agents/teams/dirs?host=mini")).text
    assert "~/dev/proj-a" in opts and ".hidden" not in opts and "a file" not in opts
    assert "~/dev/proj-a" not in (await c.get("/dashboard/agents/teams/dirs?host=macbook")).text
    wiz = (await c.get("/dashboard/agents/teams/new")).text
    # the macbook has no team-supervisor that ever reported to the hub: said so, and greyed out (TEAMS-ANY-MACHINE)
    assert "this machine" not in wiz and "Mac mini</label>" in wiz
    assert "no team-supervisor yet" in wiz


async def test_team_files_upload_download_and_the_refusals(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    up = lambda name, data: c.post(  # noqa: E731
        "/dashboard/work/teams/real1/files",
        headers=HX,
        files={"file": (name, data, "application/octet-stream")},
    )
    ok = await up("notes.md", b"# hello\n")
    assert ok.status_code == 200 and ok.json()["name"] == "notes.md"
    listing = (await c.get("/dashboard/fragments/work/teams/real1/files")).text
    assert "notes.md" in listing and "/files/" in listing and 'name="file"' in listing
    fid = listing.split("/dashboard/work/teams/real1/files/")[1].split('"')[0]
    dl = await c.get(f"/dashboard/work/teams/real1/files/{fid}")
    assert dl.status_code == 200 and dl.content == b"# hello\n"
    assert (
        "attachment" in dl.headers["content-disposition"]
        and dl.headers["x-content-type-options"] == "nosniff"
    )
    assert (await up("x.exe", b"MZ0000")).status_code == 422
    assert (await up("fake.png", b"not a png")).status_code == 422
    assert (
        await c.post("/dashboard/work/teams/real1/files", files={"file": ("a.md", b"x")})
    ).status_code == 403  # csrf
    assert (await c.get("/dashboard/work/teams/real1/files/NOPE")).status_code == 404
    name = (await up("../../evil.md", b"# x\n")).json()["name"]
    assert "/" not in name and ".." not in name


async def test_upload_needs_a_length_is_capped_and_an_unseen_team_is_refused_before_anything_is_read(
    hub,
):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    url = "/dashboard/work/teams/real1/files"

    async def chunks():  # no Content-Length: chunked body
        yield b"# hello\n"

    assert (await c.post(url, headers=HX, content=chunks())).status_code == 411
    big = b"a" * (10 * 1024 * 1024 + 70 * 1024)
    assert (await c.post(url, headers=HX, files={"file": ("big.txt", big)})).status_code == 413
    # a team that does not exist is 404 before the body is parsed (even a tiny file)
    r = await c.post(
        "/dashboard/work/teams/ghost/files", headers=HX, files={"file": ("a.md", b"x")}
    )
    assert r.status_code == 404
    # and an oversized body for an unseen team is 404, not 413: the team is checked first
    r = await c.post(
        "/dashboard/work/teams/ghost/files", headers=HX, files={"file": ("big.txt", big)}
    )
    assert r.status_code == 404


async def test_directory_picker_skips_symlinks(hub, tmp_path, monkeypatch):
    from pathlib import Path

    (tmp_path / "dev" / "real-dir").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "dev" / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    opts = (await c.get("/dashboard/agents/teams/dirs?host=mini")).text
    assert "~/dev/real-dir" in opts and "linked" not in opts


async def test_every_new_teams_route_refuses_anonymous_and_non_owner_tokens(hub):
    from tests.console.test_console import client

    hub.app.state.console_probe = fake_probe()
    owner = await login(hub)
    await make_team(owner)
    tok = await hub.make("w1")
    anon, other = client(hub.app), client(hub.app, cookies={"hub_session": tok})
    gets = [
        "/dashboard/teams/stream",
        "/dashboard/fragments/teams-grid",
        "/dashboard/agents/teams/new",
        "/dashboard/agents/teams/dirs",
        "/dashboard/agents/teams/runs/x/stream",
        "/dashboard/agents/teams/real1",
        "/dashboard/agents/teams/real1/members/real1-lead-1",
        "/dashboard/fragments/teams/real1/hierarchy",
        "/dashboard/work",
        "/dashboard/fragments/directives",
        "/dashboard/fragments/teams-health",
        "/dashboard/work/directives/new",
        "/dashboard/work/directives/x",
        "/dashboard/work/teams/real1",
        "/dashboard/fragments/needs-you",
        "/dashboard/work/teams/real1/files/x",
    ] + [
        f"/dashboard/fragments/work/teams/real1/{p}"
        for p in ("stats", "directives", "pipeline", "discussion", "files", "agents")
    ]
    posts = [
        "/dashboard/agents/teams",
        "/dashboard/agents/teams/real1/pause",
        "/dashboard/work/directives",
        "/dashboard/work/teams/real1/tasks",
        "/dashboard/work/teams/real1/tasks/x/move",
        "/dashboard/work/teams/real1/discussion",
        "/dashboard/work/teams/real1/files",
    ]
    for who, cl in (("anonymous", anon), ("agent token", other)):
        for p in gets:
            r = await cl.get(p)
            assert r.status_code in (303, 401, 403), (who, p, r.status_code)
        for p in posts:
            r = await cl.post(p, headers=HX, data={"title": "x"})
            assert r.status_code in (303, 401, 403), (who, p, r.status_code)
    # the owner session still gets in (the list is not just broken)
    assert (await owner.get("/dashboard/fragments/teams-grid")).status_code == 200


def _levels(managers: int, engineers: int):
    """What the wizard's levels step sends (teams_tree.js fromLevels): lead, Manager 1..n, Engineer 1..k numbered across the team."""
    ms = [
        {
            "role_key": "lead",
            "role_title": "Team lead",
            "parent": None,
            "model": "opus",
            "effort": "high",
        }
    ]
    for i in range(managers):
        ms.append(
            {
                "role_key": "manager",
                "role_title": f"Manager {i + 1}",
                "parent": 0,
                "model": "sonnet",
                "effort": "high",
            }
        )
    n = 0
    for m in range(managers or 1):  # no managers: the engineers report to the lead
        for _ in range(engineers):
            n += 1
            ms.append(
                {
                    "role_key": "engineer",
                    "role_title": f"Engineer {n}",
                    "parent": 1 + m if managers else 0,
                    "model": "sonnet",
                    "effort": "high",
                }
            )
    return ms


async def _post_team(c, slug, members):
    return await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": slug,
            "name": slug.title(),
            "color": "teal",
            "purpose": "only for this test",
            "host": "mini",
            "home_dir": f"/Users/someone/dev/{slug}",
            "members": json.dumps(members),
            "policies": "{}",
        },
    )


async def test_hierarchy_step_levels_payload_makes_the_tree_the_wizard_drew(hub):
    """TASK-161: the members the levels/org-chart step sends become exactly that tree on the hub, whatever the array order."""
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    ms = _levels(2, 2)
    # a child added to Engineer 1 in the org chart is appended at the END of the array (the old drawing bug put it under Engineer 4)
    ms.append(
        {
            "role_key": "engineer",
            "role_title": "Helper",
            "parent": 3,
            "model": "haiku",
            "effort": "max",
        }
    )
    assert (await _post_team(c, "lv1", ms)).status_code == 200
    frag = (await c.get("/dashboard/fragments/teams/lv1/hierarchy")).text

    # the chart shows the name alone (the id is the line under it and the title=, UI-POLISH), so match the whole name
    def block(title):  # the <li> of one member
        i = frag.index(f">{title}</b>")
        return frag[i:]

    # Helper is nested inside Engineer 1's <li>: between Engineer 1 and Engineer 2 in document order, inside a <ul>
    assert frag.index(">Engineer 1</b>") < frag.index(">Helper</b>") < frag.index(">Engineer 2</b>")
    assert re.search(r">Engineer 1</b>.*?<ul>\s*<li>.*?>Helper</b>", frag, re.S)
    assert block("Engineer 3").count(">Helper</b>") == 0


async def test_wizard_post_still_refuses_forged_hierarchies_server_side(hub):
    """The browser's cycle rule is a convenience: the hub validates again. Two leads, a cycle, a parent out of range and 41 agents are all refused."""
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    two_leads = _levels(0, 1) + [
        {
            "role_key": "lead",
            "role_title": "Other",
            "parent": None,
            "model": "opus",
            "effort": "high",
        }
    ]
    cyc = _levels(1, 1)
    cyc[0]["parent"] = 2  # the lead reports to its own engineer
    far = _levels(0, 1)
    far[1]["parent"] = 9
    too_many = _levels(0, 40)
    for slug, ms in (("f1", two_leads), ("f2", cyc), ("f3", far), ("f4", too_many)):
        r = await _post_team(c, slug, ms)
        assert r.status_code == 422, (slug, r.status_code, r.text[:200])
    assert (
        await _post_team(c, "f5", _levels(6, 5))
    ).status_code == 200  # 1 + 6 + 30 = 37 agents is allowed


async def test_wizard_accepts_exactly_the_hubs_member_cap_and_serves_the_levels_step(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    assert (
        await _post_team(c, "cap40", _levels(0, 39))
    ).status_code == 200  # lead + 39 = 40: the hub's MAX_MEMBERS
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    for needle in (
        'data-seg="lead"',
        'data-step-of="managers"',
        'data-step-of="engineers"',
        "data-finetune",
        'id="orgcanvas"',
        'id="orgoutline"',
        'id="orgpanel"',
        'data-preset="2,2"',
    ):
        assert needle in wiz, needle
    assert (
        'id="builder"' not in wiz and "data-addroot" not in wiz
    )  # the array-order member list is gone
    assert (
        'data-max="40"' in wiz and "at most 40 agents" in wiz
    )  # from the hub's MAX_MEMBERS, not typed into the template
    tree = (await c.get("/dashboard/fragments/teams/cap40/hierarchy")).text
    assert (
        "data-tree=" in tree and "<ul>" in tree
    )  # the shared JS layout reads it; the nested list stays as the no-JS fallback
    page = (await c.get("/dashboard/agents")).text
    assert page.index("teams_tree.js") < page.index(
        "teams.js"
    )  # the model loads before the wizard that uses it


async def test_wizard_policy_choices_all_reach_the_api_and_read_back(hub):
    """TASK-164: Desktop control, Quiet hours and Permission mode used to be dropped by the flat -> API conversion."""
    from hub.console.teams_db import DESKTOP_ROLES

    # conversion for every option
    for flat, roles in (("denied", []), ("lead", ["lead"]), ("lead_managers", ["lead", "manager"])):
        n = nested_policies({"desktop": flat})
        assert n["desktop_control"] == {"allowed_roles": roles} and DESKTOP_ROLES[flat] == tuple(
            roles
        )
        assert flat_policies({"desktop_control": n["desktop_control"]})["desktop"] == flat
    assert "desktop_control" not in nested_policies(
        {"desktop": "everyone"}
    )  # unknown: the service default stays
    for q, want in (
        ("23:00-07:00", ("23:00", "07:00")),
        ("22:00-08:00", ("22:00", "08:00")),
        ("none", ("00:00", "00:00")),
    ):
        n = nested_policies({"quiet_hours": q})
        assert (n["quiet_hours"]["start"], n["quiet_hours"]["end"]) == want
        assert flat_policies({"quiet_hours": n["quiet_hours"]})["quiet_hours"] == (
            q if q != "none" else "none"
        )
    assert "quiet_hours" not in nested_policies({"quiet_hours": "25:00-99:99"})
    for mode in ("auto", "bypass_gate", "accept_edits", "default"):
        assert nested_policies({"permission": mode})["permission_mode"] == mode
    assert "permission_mode" not in nested_policies({"permission": "yolo"})
    # through the real wizard POST and the real service
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    r = await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": "pol1", "name": "Pol One", "color": "teal", "purpose": "only for this test", "host": "mini", "home_dir": "/Users/someone/dev/pol1",
            "members": json.dumps(MEMBERS),
            "policies": json.dumps({"permission": "auto", "desktop": "lead_managers", "quiet_hours": "none"}),
        },
    )  # fmt: skip
    assert r.status_code == 200, r.text
    page = (await c.get("/dashboard/agents/teams/pol1")).text
    assert (
        "Auto mode" in page
        and "Desktop control: lead + managers" in page
        and "No quiet hours" in page
    )
    bad = await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": "pol2", "name": "Pol Two", "color": "teal", "purpose": "only for this test", "host": "mini", "home_dir": "/Users/someone/dev/pol2",
            "members": json.dumps(MEMBERS), "policies": json.dumps({"permission": "yolo"}),
        },
    )  # fmt: skip
    assert (
        bad.status_code == 200
    )  # an unknown value is not sent: the service default (bypass + gate) applies, nothing silently wrong
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    assert (
        wiz.index("Auto mode (recommended)")
        < wiz.index("Bypass + forbidden-ops gate")
        < wiz.index("Accept edits")
        < wiz.index("Default (asks)")
    )
    for needle in (
        "Lead + managers",
        "None (speak any time)",
        "10 PM - 8 AM",
        "does not block Claude in Chrome",
        "console and hub notices still arrive at once",
    ):
        assert needle in wiz, needle


async def test_api_validates_the_permission_mode_auto():
    from hub.teams import service as ts
    from hub.teams.common import HubError

    for mode in ("auto", "bypass_gate", "accept_edits", "default"):
        assert ts.normalize_policies({"permission_mode": mode})["permission_mode"] == mode
    with pytest.raises(HubError) as e:
        ts.normalize_policies({"permission_mode": "yolo"})
    assert e.value.status_code == 422 and "auto" in str(e.value.detail)
    assert ts.normalize_policies({"quiet_hours": {"start": "00:00", "end": "00:00"}})[
        "quiet_hours"
    ] == {"start": "00:00", "end": "00:00"}
    assert ts.normalize_policies({"desktop_control": {"allowed_roles": ["manager", "lead"]}})[
        "desktop_control"
    ] == {"allowed_roles": ["lead", "manager"]}


async def test_the_wizard_offers_fable_first_and_a_team_with_a_fable_member_is_made(hub):
    """MODEL-FABLE: the model buttons are Fable, Opus, Sonnet, Haiku; a Fable member is accepted and shown as Fable."""
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    wiz = (await c.get("/dashboard/agents/teams/new")).text
    labels = re.findall(r'data-v="(\w+)" aria-pressed="false">(\w+)</button>', wiz)
    assert [v for v, _ in labels[:4]] == ["fable", "opus", "sonnet", "haiku"]
    members = [dict(m) for m in MEMBERS]
    members[1]["model"] = "fable"
    r = await c.post(
        "/dashboard/agents/teams",
        headers=HX,
        data={
            "slug": "fab1", "name": "Fab One", "color": "teal", "purpose": "tries a fable member", "host": "mini",
            "home_dir": "/Users/someone/dev/fab1", "members": json.dumps(members),
        },
    )  # fmt: skip
    assert r.status_code == 200, r.text
    row = await hub.db.fetchone(
        "SELECT model FROM team_members WHERE team_id='fab1' AND removed_at IS NULL ORDER BY position DESC"
    )
    assert row["model"] == "fable"
