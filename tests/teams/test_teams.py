"""Teams data model, REST, permission matrix (TASK-150, docs/80-agent-teams-api.md §1–§2)."""

from __future__ import annotations

import pytest

from tests.teams.conftest import MEMBERS, make_team, spec


async def test_create_validates_and_plans_ids(hub):
    c, h = hub.client, hub.h(hub.admin)
    r = await c.post("/v1/teams?dry_run=true", headers=h, json=spec())
    assert r.status_code == 200
    assert [m["agent_id"] for m in r.json()["planned"]["members"]] == [
        "kg2-lead-1",
        "kg2-engineer-1",
        "kg2-engineer-2",
    ]
    assert (await c.get("/v1/teams", headers=h)).json()["teams"] == []  # a dry run stores nothing
    bad = [
        spec(
            members=[{**MEMBERS[1], "parent_key": None}, {**MEMBERS[0], "parent_key": None}]
        ),  # two roots
        spec(members=[{**MEMBERS[0], "parent_key": "e1"}, MEMBERS[1]]),  # no root, cycle
        spec(members=[MEMBERS[0], {**MEMBERS[1], "parent_key": "ghost"}]),
        spec(members=[]),
        spec(color="mauve"),
        spec(host="Mini Box"),
        spec(id="Bad Slug"),
        spec(policies={"nope": 1}),
        spec(policies={"usage_monitor": {"percent": 50}}),
        spec(members=[MEMBERS[0], {**MEMBERS[1], "model": ""}]),
    ]
    for b in bad:
        r = await c.post("/v1/teams", headers=h, json=b)
        assert r.status_code == 422, (b, r.text)


async def test_create_makes_team_room_run_and_members(hub):
    t = await make_team(hub)
    r = await t.call("owner", "GET", "/v1/teams/kg2")
    team = r.json()
    assert team["status"] == "provisioning" and team["lead_agent_id"] == "kg2-lead-1"
    assert team["policies"]["usage_monitor"] == {"enabled": True, "percent": 95}
    assert team["hierarchy"]["agent_id"] == "kg2-lead-1" and len(team["hierarchy"]["children"]) == 2
    assert all(m["agent_ready"] for m in team["members"])
    room = await hub.db.fetchone("SELECT * FROM rooms WHERE id=?", (team["room_id"],))
    assert room["name"] == "team-kg2"
    roles = {
        r["agent_id"]: r["role"]
        for r in await hub.db.fetchall(
            "SELECT agent_id, role FROM members WHERE room_id=?", (team["room_id"],)
        )
    }
    assert (
        roles["ayman"] == "owner"
        and roles["kg2-lead-1"] == "admin"
        and roles["kg2-engineer-1"] == "member"
    )
    runs = (await t.call("owner", "GET", "/v1/teams/kg2/provision-runs")).json()["runs"]
    assert runs[0]["action"] == "create" and runs[0]["state"] == "requested"
    assert (await t.call("owner", "POST", "/v1/teams", json=spec())).status_code == 409  # id taken


async def test_permission_matrix_teams(hub):
    t = await make_team(hub)
    # visibility: members and directors/admin/owner see it; an outsider gets 404 (same as missing) and an empty list
    for who in ("owner", "admin", "director", "lead", "e1"):
        assert (await t.call(who, "GET", "/v1/teams/kg2")).status_code == 200, who
    assert (await t.call("outsider", "GET", "/v1/teams/kg2")).status_code == 404
    assert (await t.call("outsider", "GET", "/v1/teams/nope")).status_code == 404
    assert (await t.call("outsider", "GET", "/v1/teams")).json()["teams"] == []
    assert len((await t.call("e1", "GET", "/v1/teams")).json()["teams"]) == 1
    # create: owner/admin/director only
    for who, code in (
        ("outsider", 403),
        ("e1", 403),
        ("lead", 403),
        ("director", 201),
        ("admin", 201),
    ):
        r = await t.call(who, "POST", "/v1/teams", json=spec(id=f"t-{who}", name=f"T {who}"))
        assert r.status_code == code, (who, r.text)
    # edit: lead of the team yes, plain member no, outsider 404
    assert (
        await t.call("lead", "PATCH", "/v1/teams/kg2", json={"focus": "ship"})
    ).status_code == 200
    assert (await t.call("e1", "PATCH", "/v1/teams/kg2", json={"focus": "x"})).status_code == 403
    assert (
        await t.call("outsider", "PATCH", "/v1/teams/kg2", json={"focus": "x"})
    ).status_code == 404
    # a lead of ANOTHER team cannot edit this one
    assert (
        await t.call("lead", "PATCH", "/v1/teams/t-lead", json={"focus": "mine"})
    ).status_code in (200, 404)
    # status set directly: owner/admin only
    assert (
        await t.call("lead", "PATCH", "/v1/teams/kg2", json={"status": "running"})
    ).status_code == 403
    assert (
        await t.call("owner", "PATCH", "/v1/teams/kg2", json={"status": "running"})
    ).status_code == 200
    # unauthenticated
    assert (await hub.client.get("/v1/teams")).status_code == 401


async def test_policies_validation_and_merge(hub):
    t = await make_team(hub)
    r = await t.call(
        "owner",
        "PATCH",
        "/v1/teams/kg2",
        json={"policies": {"max_busy": 3, "quiet_hours": {"start": "22:00", "end": "06:30"}}},
    )
    p = r.json()["policies"]
    assert (
        p["max_busy"] == 3
        and p["quiet_hours"]["start"] == "22:00"
        and p["usage_monitor"]["percent"] == 95
    )  # merged over defaults
    for bad in (
        {"max_busy": 9},
        {"no_subagents": "yes"},
        {"compaction_lead": {"mode": "percent", "percent": 90}},
        {"permission_mode": "yolo"},
        {"quiet_hours": {"start": "25:00", "end": "07:00"}},
        {"desktop_control": {"allowed_roles": ["wizard"]}},
        {"reports_to": {"kind": "team"}},
    ):
        r = await t.call("owner", "PATCH", "/v1/teams/kg2", json={"policies": bad})
        assert r.status_code == 422, bad
    # a policy change creates an `edit` run
    runs = (await t.call("owner", "GET", "/v1/teams/kg2/provision-runs")).json()["runs"]
    assert any(r["action"] == "edit" for r in runs)


async def test_members_hierarchy_rules(hub):
    t = await make_team(hub)
    m = await t.call(
        "owner",
        "POST",
        "/v1/teams/kg2/members",
        json={
            "role_title": "Reviewer",
            "role_key": "reviewer",
            "parent_agent_id": "kg2-engineer-1",
            "model": "opus",
        },
    )
    assert (
        m.status_code == 201
        and m.json()["agent_id"] == "kg2-reviewer-1"
        and not m.json()["agent_ready"]
    )
    # cycle: lead cannot go under its descendant; the lead cannot be re-parented or removed
    assert (
        await t.call(
            "owner",
            "PATCH",
            "/v1/teams/kg2/members/kg2-engineer-1",
            json={"parent_agent_id": "kg2-reviewer-1"},
        )
    ).status_code == 409
    assert (
        await t.call(
            "owner",
            "PATCH",
            "/v1/teams/kg2/members/kg2-lead-1",
            json={"parent_agent_id": "kg2-engineer-1"},
        )
    ).status_code == 409
    assert (await t.call("owner", "DELETE", "/v1/teams/kg2/members/kg2-lead-1")).status_code == 409
    # re-parent ok, then removing a manager re-parents its reports
    assert (
        await t.call(
            "owner",
            "PATCH",
            "/v1/teams/kg2/members/kg2-reviewer-1",
            json={"parent_agent_id": "kg2-lead-1", "model": "sonnet"},
        )
    ).json()["model"] == "sonnet"
    await t.call(
        "owner",
        "PATCH",
        "/v1/teams/kg2/members/kg2-engineer-2",
        json={"parent_agent_id": "kg2-engineer-1"},
    )
    assert (
        await t.call("owner", "DELETE", "/v1/teams/kg2/members/kg2-engineer-1")
    ).status_code == 204
    team = (await t.call("owner", "GET", "/v1/teams/kg2")).json()
    e2 = next(x for x in team["members"] if x["agent_id"] == "kg2-engineer-2")
    assert e2["parent_agent_id"] == "kg2-lead-1" and len(team["members"]) == 3
    # removed member left the room, and a plain member cannot edit
    assert not await hub.db.fetchone(
        "SELECT 1 FROM members WHERE room_id=? AND agent_id='kg2-engineer-1'", (team["room_id"],)
    )
    assert (
        await t.call(
            "e2",
            "POST",
            "/v1/teams/kg2/members",
            json={"role_title": "x", "parent_agent_id": "kg2-lead-1", "model": "haiku"},
        )
    ).status_code == 403
    # bad input
    assert (
        await t.call(
            "owner",
            "POST",
            "/v1/teams/kg2/members",
            json={
                "role_title": "x",
                "role_key": "lead",
                "parent_agent_id": "kg2-lead-1",
                "model": "opus",
            },
        )
    ).status_code == 422
    assert (
        await t.call(
            "owner",
            "POST",
            "/v1/teams/kg2/members",
            json={"role_title": "x", "parent_agent_id": "ghost", "model": "opus"},
        )
    ).status_code == 422


async def test_lifecycle_transitions_and_runs(hub):
    t = await make_team(hub)
    # status is `provisioning` until the engine finishes: stop of a never-provisioned team is immediate
    assert (await t.call("e1", "POST", "/v1/teams/kg2/start")).status_code == 403
    r = await t.call("lead", "POST", "/v1/teams/kg2/pause")
    assert r.status_code == 409  # not running
    assert (await t.call("owner", "POST", "/v1/teams/kg2/stop")).json()["team"][
        "status"
    ] == "stopped"
    r = await t.call("owner", "POST", "/v1/teams/kg2/start")
    assert (
        r.status_code == 202
        and r.json()["run"]["action"] == "start"
        and r.json()["team"]["status"] == "stopped"
    )  # engine flips it
    run = r.json()["run"]["id"]
    assert (
        await t.call("owner", "POST", "/v1/teams/kg2/start")
    ).status_code == 202  # asking again is not an error: it is the same run (TEAM-CONTROLS)
    c = await t.call("director", "POST", f"/v1/provision-runs/{run}/claim")
    assert c.status_code == 200 and c.json()["state"] == "running"
    assert (
        await t.call("admin", "POST", f"/v1/provision-runs/{run}/claim")
    ).status_code == 409  # one engine wins
    assert (await t.call("e1", "POST", f"/v1/provision-runs/{run}/claim")).status_code == 403
    assert (
        await t.call(
            "director",
            "POST",
            f"/v1/provision-runs/{run}/steps",
            json={"step": "validate", "state": "ok", "detail": "fine"},
        )
    ).status_code == 200
    assert (
        await t.call(
            "director",
            "POST",
            f"/v1/provision-runs/{run}/steps",
            json={"step": "BAD", "state": "ok"},
        )
    ).status_code == 422
    assert (
        await t.call(
            "director",
            "POST",
            f"/v1/provision-runs/{run}/steps",
            json={"step": "launch", "state": "weird"},
        )
    ).status_code == 422
    # a different director may not write another engine's steps
    other = await hub.make("director2", scopes=["hub:read", "hub:directives"])
    assert (
        await hub.client.post(
            f"/v1/provision-runs/{run}/steps",
            headers=hub.h(other),
            json={"step": "x", "state": "ok"},
        )
    ).status_code == 403
    fin = await t.call(
        "director", "POST", f"/v1/provision-runs/{run}/finish", json={"state": "succeeded"}
    )
    assert fin.status_code == 200 and fin.json()["state"] == "succeeded"
    assert (await t.call("owner", "GET", "/v1/teams/kg2")).json()["status"] == "running"
    assert (
        await t.call(
            "director", "POST", f"/v1/provision-runs/{run}/steps", json={"step": "x", "state": "ok"}
        )
    ).status_code == 409  # finished
    # the spec for the launcher
    sp = (await t.call("director", "GET", f"/v1/provision-runs/{run}/spec")).json()
    assert sp["host"] == "mini" and len(sp["members"]) == 3 and sp["agents_ready"] and sp["room_id"]
    assert (await t.call("e1", "GET", f"/v1/provision-runs/{run}/spec")).status_code == 403
    # run details visible to members, not outsiders; pending list is for drivers
    assert (await t.call("e1", "GET", f"/v1/provision-runs/{run}")).json()["steps"][0][
        "step"
    ] == "validate"
    assert (await t.call("outsider", "GET", f"/v1/provision-runs/{run}")).status_code == 404
    assert (await t.call("e1", "GET", "/v1/provision-runs")).status_code == 403
    pend = (await t.call("director", "GET", "/v1/provision-runs?host=mini")).json()["runs"]
    assert (
        pend == []
    )  # one start, one run; the stop before it called off the waiting create (TEAM-CONTROLS)
    # pause/resume now legal
    assert (await t.call("lead", "POST", "/v1/teams/kg2/pause")).status_code == 202


async def test_finish_failed_sets_failed_and_silent_runs_are_failed(hub):
    from datetime import UTC, datetime, timedelta

    from hub.teams import provision

    t = await make_team(hub)
    run = (await t.call("owner", "GET", "/v1/teams/kg2/provision-runs")).json()["runs"][0]["id"]
    await t.call("director", "POST", f"/v1/provision-runs/{run}/claim")
    await t.call(
        "director",
        "POST",
        f"/v1/provision-runs/{run}/steps",
        json={"step": "identities", "state": "failed", "detail": "keychain locked"},
    )
    r = await t.call(
        "director",
        "POST",
        f"/v1/provision-runs/{run}/finish",
        json={"state": "failed", "detail": "identities"},
    )
    assert r.json()["state"] == "failed"
    assert (await t.call("owner", "GET", "/v1/teams/kg2")).json()["status"] == "failed"
    # silent: a running run with no step for > 30 min is failed by the sweep
    r2 = (await t.call("owner", "POST", "/v1/teams/kg2/start")).json()["run"]["id"]
    await t.call("director", "POST", f"/v1/provision-runs/{r2}/claim")
    assert await provision.sweep_silent(hub.db, hub.app.state) == []  # fresh
    done = await provision.sweep_silent(
        hub.db, hub.app.state, now_dt=datetime.now(UTC) + timedelta(minutes=31)
    )
    assert done == [r2]
    assert (await provision.get_run_internal(hub.db, r2))["state"] == "failed"


async def test_provision_stream_replays_then_follows(hub):
    import asyncio

    from hub.teams import provision
    from hub.teams.common import BUS  # noqa: F401

    t = await make_team(hub)
    run = (await t.call("owner", "GET", "/v1/teams/kg2/provision-runs")).json()["runs"][0]["id"]
    owner_ctx = await _ctx(hub, "ayman")
    await t.call("director", "POST", f"/v1/provision-runs/{run}/claim")
    gen = provision.stream(hub.db, owner_ctx, "kg2", run)
    first = await gen.__anext__()
    assert first[0] == "run" and first[1]["run"]["state"] == "running"

    async def drive() -> None:
        await t.call(
            "director",
            "POST",
            f"/v1/provision-runs/{run}/steps",
            json={"step": "validate", "state": "ok"},
        )
        await t.call(
            "director", "POST", f"/v1/provision-runs/{run}/finish", json={"state": "succeeded"}
        )

    task = asyncio.create_task(drive())
    got = [f async for f in gen]
    await task
    assert [g[0] for g in got] == ["step", "done"] and got[1][1]["team_status"] == "running"
    # outsiders cannot open it; an unknown run is a 404, a finished run replays and ends
    from hub.rooms.errors import HubError

    with pytest.raises(HubError):
        await provision.stream(hub.db, await _ctx(hub, "outsider"), "kg2", run).__anext__()
    again = [f async for f in provision.stream(hub.db, owner_ctx, "kg2", run)]
    assert [g[0] for g in again] == ["run", "done"]


async def _ctx(hub, agent_id):
    from hub.auth.deps import AuthContext

    r = await hub.db.fetchone("SELECT * FROM agents WHERE id=?", (agent_id,))
    import json

    return AuthContext(
        agent_id,
        r["kind"],
        r["trust_tier"],
        r["lifecycle"],
        None,
        frozenset(json.loads(r["scopes"])),
        "t",
    )


async def test_member_state_reports(hub):
    t = await make_team(hub)
    body = {
        "host": "mini",
        "members": [
            {
                "agent_id": "kg2-engineer-1",
                "state": "busy",
                "ctx_pct": 41,
                "working_on": "wire the API",
                "at": "x",
            },
            {"agent_id": "ghost", "state": "idle"},
        ],
    }
    assert (await t.call("e1", "PUT", "/v1/teams/kg2/member-state", json=body)).status_code == 403
    r = await t.call("director", "PUT", "/v1/teams/kg2/member-state", json=body)
    got = r.json()
    assert (got["ok"], got["accepted"], got["ignored"]) == (True, 1, 1)
    # BRAIN-BLIND: who may read the Brain now, for a host whose saved copy of the team is older than the right
    assert got["brain"] == []
    await hub.db.conn.execute(
        "UPDATE agents SET scopes = scopes || ' brain:read' WHERE id='kg2-lead-1'"
    )
    await hub.db.conn.commit()
    again = await t.call("director", "PUT", "/v1/teams/kg2/member-state", json=body)
    assert again.json()["brain"] == ["kg2-lead-1"]
    # TASK-204: nobody is connected; only engineer-1 has used its own token just now (its refused try above)
    assert [a for a, on in got["live"].items() if on] == ["kg2-engineer-1"] and len(
        got["live"]
    ) == 3
    m = next(
        x
        for x in (await t.call("owner", "GET", "/v1/teams/kg2")).json()["members"]
        if x["agent_id"] == "kg2-engineer-1"
    )
    assert (
        m["status"] == "busy"
        and m["ctx_pct"] == 41
        and m["working_on"] == "wire the API"
        and m["last_active"]
    )
    for bad in (
        {"members": [{"agent_id": "kg2-lead-1", "state": "wat"}]},
        {"members": [{"agent_id": "kg2-lead-1", "state": "idle", "ctx_pct": 101}]},
    ):
        assert (
            await t.call("director", "PUT", "/v1/teams/kg2/member-state", json=bad)
        ).status_code == 422
    # a stale report reads as down
    await hub.db.conn.execute("UPDATE team_member_state SET reported_at='2020-01-01T00:00:00.000Z'")
    await hub.db.conn.commit()
    m = next(
        x
        for x in (await t.call("owner", "GET", "/v1/teams/kg2")).json()["members"]
        if x["agent_id"] == "kg2-engineer-1"
    )
    assert m["status"] == "down"


async def test_links_and_archive(hub):
    t = await make_team(hub)
    r = await t.call(
        "e1",
        "POST",
        "/v1/teams/kg2/links",
        json={"url": "https://example.com/spec", "label": "Spec"},
    )
    assert r.status_code == 201
    lid = r.json()["id"]
    for bad in (
        {"url": "javascript:alert(1)", "label": "x"},
        {"url": "ftp://x.y/z", "label": "x"},
        {"url": "https://a.b/c", "label": ""},
    ):
        assert (await t.call("e1", "POST", "/v1/teams/kg2/links", json=bad)).status_code == 422
    assert (
        await t.call(
            "outsider", "POST", "/v1/teams/kg2/links", json={"url": "https://a.b/c", "label": "x"}
        )
    ).status_code == 404
    assert (
        await t.call("e2", "DELETE", f"/v1/teams/kg2/links/{lid}")
    ).status_code == 403  # not theirs, not a manager
    assert (await t.call("lead", "DELETE", f"/v1/teams/kg2/links/{lid}")).status_code == 204
    assert (
        await t.call("e1", "DELETE", "/v1/teams/kg2")
    ).status_code == 403  # archive: owner/admin/director
    assert (await t.call("owner", "DELETE", "/v1/teams/kg2")).status_code == 204
    assert (await t.call("owner", "GET", "/v1/teams")).json()["teams"] == []
    assert (await t.call("owner", "POST", "/v1/teams/kg2/start")).status_code == 409


async def test_rotate_token_endpoint(hub):
    t = await make_team(hub)
    old = t.tok["e1"]
    assert (await t.call("e1", "POST", "/v1/agents/kg2-engineer-1/token/rotate")).status_code == 403
    r = await t.call("admin", "POST", "/v1/agents/kg2-engineer-1/token/rotate")
    assert r.status_code == 200 and r.json()["token"] != old
    assert (await hub.client.get("/v1/teams", headers=hub.h(old))).status_code == 401
    assert (await hub.client.get("/v1/teams", headers=hub.h(r.json()["token"]))).status_code == 200
    assert (await t.call("admin", "POST", "/v1/agents/ghost/token/rotate")).status_code == 404


async def test_scope_exists_and_tiers():
    from hub.auth import scopes as sc

    assert "hub:directives" in sc.ALL_SCOPES
    assert (
        "hub:directives" in sc.TIER_MAX_SCOPES["owner"]
        and "hub:directives" in sc.TIER_MAX_SCOPES["local"]
    )
    assert (
        "hub:directives" not in sc.TIER_MAX_SCOPES["public"]
        and "hub:directives" not in sc.TIER_MAX_SCOPES["external"]
    )
    assert "hub:directives" not in sc.SESSION_DEFAULT_SCOPES


async def test_lead_of_team_a_has_no_reach_into_team_b(hub):
    """eng3 review HIGH: hub:directives (held by every lead) is NOT cross-team power; only owner/admin/hub:teams are."""
    t = await make_team(hub)
    other = {
        "id": "zz",
        "name": "Other Team",
        "host": "mini",
        "members": [{"key": "l", "role_title": "Lead", "role_key": "lead", "model": "opus"}],
    }
    assert (await t.call("owner", "POST", "/v1/teams", json=other)).status_code == 201
    await t.call("owner", "POST", "/v1/teams/zz/room/sync")
    k = (await t.call("lead_b", "POST", "/v1/teams/zz/tasks", json={"title": "b work"})).json()[
        "id"
    ]
    d = {"title": "D", "definition_of_done": "x", "assign": {"team_id": "kg2"}}
    # the lead of kg2 against team zz: invisible and untouchable (404, same as a missing team)
    calls = [
        ("GET", "/v1/teams/zz", None), ("PATCH", "/v1/teams/zz", {"focus": "x"}), ("POST", "/v1/teams/zz/stop", None),
        ("POST", "/v1/teams/zz/post", {"text": "hi"}), ("POST", "/v1/teams/zz/tasks", {"title": "x"}),
        ("GET", "/v1/teams/zz/pipeline", None), ("GET", "/v1/teams/zz/files", None), ("POST", "/v1/teams/zz/members", {"role_title": "x", "parent_agent_id": "zz-lead-1", "model": "opus"}),
        ("DELETE", "/v1/teams/zz", None), ("PUT", f"/v1/tasks/{k}/stage", {"stage": "in_progress"}), ("POST", f"/v1/tasks/{k}/block", {"on_kind": "owner", "on_id": "ayman", "reason": "x"}),
        ("GET", "/v1/teams/zz/stats", None), ("POST", "/v1/teams/zz/room/sync", None),
    ]  # fmt: skip
    for method, path, body in calls:
        r = await t.call("lead", method, path, **({"json": body} if body is not None else {}))
        assert r.status_code in (403, 404), (method, path, r.status_code)
    assert (await t.call("lead", "GET", "/v1/teams")).json()["teams"][0]["id"] == "kg2"
    assert len((await t.call("lead", "GET", "/v1/teams")).json()["teams"]) == 1
    # directives: own team yes, another team's lead's team no, agents of another team no
    assert (await t.call("lead", "POST", "/v1/directives", json=d)).status_code == 201
    assert (
        await t.call("lead", "POST", "/v1/directives", json={**d, "assign": {"team_id": "zz"}})
    ).status_code == 404
    assert (
        await t.call(
            "lead", "POST", "/v1/directives", json={**d, "assign": {"agent_ids": ["zz-lead-1"]}}
        )
    ).status_code == 404
    rr = await t.call(
        "lead", "POST", "/v1/directives", json={**d, "assign": {"agent_ids": ["kg2-engineer-1"]}}
    )
    assert rr.status_code == 201, rr.text
    own = (await t.call("lead", "POST", "/v1/directives", json=d)).json()["id"]
    zd = (
        await t.call("owner", "POST", "/v1/directives", json={**d, "assign": {"team_id": "zz"}})
    ).json()["id"]
    for method, path, body in (
        ("PATCH", f"/v1/directives/{zd}", {"title": "x"}),
        ("PUT", f"/v1/directives/{zd}/assign", {"team_id": "kg2"}),
        ("DELETE", f"/v1/directives/{zd}", None),
        ("GET", f"/v1/directives/{zd}", None),
    ):
        r = await t.call("lead", method, path, **({"json": body} if body is not None else {}))
        assert r.status_code == 404, (method, path)
    assert (
        await t.call("lead", "PATCH", f"/v1/directives/{own}", json={"title": "mine"})
    ).status_code == 200
    assert (
        await t.call("lead", "PUT", f"/v1/directives/{own}/assign", json={"team_id": "zz"})
    ).status_code == 404  # cannot hand it to a team it does not lead
    ids = {
        x["id"]
        for x in (await t.call("lead", "GET", "/v1/directives?status=all")).json()["directives"]
    }
    assert zd not in ids and own in ids
    # the reverse direction, and the positive control: hub:teams (director) and the owner do reach team zz
    assert (await t.call("lead_b", "GET", "/v1/teams/kg2")).status_code == 404
    assert (
        await t.call("lead_b", "POST", "/v1/teams/kg2/pause")
    ).status_code == 403  # TASK-196: a lead of another team is refused outright
    assert (await t.call("director", "GET", "/v1/teams/zz")).status_code == 200
    assert (
        await t.call("director", "PATCH", "/v1/teams/zz", json={"focus": "x"})
    ).status_code == 200
    assert (
        await t.call("director", "POST", "/v1/teams/zz/post", json={"text": "hi from Jarvis"})
    ).status_code == 200
    assert (
        await t.call("lead_b", "PATCH", "/v1/teams/zz", json={"focus": "own"})
    ).status_code == 200  # a lead edits its OWN team
    assert (
        await t.call("director", "PATCH", f"/v1/directives/{zd}", json={"title": "ok"})
    ).status_code == 200
    # a lead cannot read run specs / report member state / list runs (host and engine identities only)
    assert (await t.call("lead", "GET", "/v1/provision-runs")).status_code == 403
    assert (
        await t.call("lead", "PUT", "/v1/teams/kg2/member-state", json={"members": []})
    ).status_code == 403


async def test_hub_teams_scope_tiers():
    from hub.auth import scopes as sc

    assert "hub:teams" in sc.TIER_MAX_SCOPES["owner"] and "hub:teams" in sc.TIER_MAX_SCOPES["local"]
    assert (
        "hub:teams" not in sc.TIER_MAX_SCOPES["public"]
        and "hub:teams" not in sc.TIER_MAX_SCOPES["external"]
    )
    assert "hub:teams" not in sc.SESSION_DEFAULT_SCOPES


async def test_only_ayman_sets_or_unsets_no_subagents(hub):
    """TASK-248 review: not the team's lead, a director with hub:teams, an owner-tier admin agent or any other token."""
    t = await make_team(hub)

    async def stored() -> bool:
        return (await t.call("owner", "GET", "/v1/teams/kg2")).json()["policies"]["no_subagents"]

    spec = {
        "name": "Second",
        "id": "second",
        "host": "mini",
        "members": [{"role_key": "lead", "role_title": "Lead", "model": "opus"}],
    }
    for value in (True, False):
        r = await t.call(
            "owner", "PATCH", "/v1/teams/kg2", json={"policies": {"no_subagents": value}}
        )
        assert r.status_code == 200 and await stored() is value, r.text
        for who in ("lead", "director", "admin", "e1", "lead_b", "outsider"):
            r = await t.call(
                who, "PATCH", "/v1/teams/kg2", json={"policies": {"no_subagents": not value}}
            )
            assert r.status_code in (403, 404), (who, r.status_code, r.text)
        for who in ("director", "admin", "lead", "e1"):
            r = await t.call(
                who, "POST", "/v1/teams", json={**spec, "policies": {"no_subagents": value}}
            )
            assert r.status_code == 403, (who, r.status_code, r.text)
        assert await stored() is value
    for who in (
        "lead",
        "director",
        "admin",
    ):  # the ones who may edit the team get the refusal itself, not "no such team"
        r = await t.call(who, "PATCH", "/v1/teams/kg2", json={"policies": {"no_subagents": True}})
        assert r.status_code == 403 and "no_subagents" in r.text, (who, r.text)
    assert (
        await t.call("director", "PATCH", "/v1/teams/kg2", json={"policies": {"max_busy": 2}})
    ).status_code == 200
