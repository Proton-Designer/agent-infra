"""TASK-196: a team lead pauses/resumes ITS team from chat (MCP tool + REST), and the status label says what is really going on."""

from __future__ import annotations

from hub.teams import status as ts
from tests.mcp.conftest import Env, with_env
from tests.teams.conftest import make_team
from tests.teams.test_teams_mcp import call, setup


async def _running(t, status="running"):
    r = await t.call("owner", "PATCH", "/v1/teams/kg2", json={"status": status})
    assert r.status_code == 200, r.text
    await _host_done(t.hub.db)


async def _host_done(db):
    """The host applied what was asked: no run of the team is left waiting (TEAM-CONTROLS: one would refuse the next action)."""
    async with db.write() as c:
        await c.execute(
            "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at)"
            " SELECT 'done-' || run_id, team_id, run_id, action, '_run', 'succeeded', NULL, at FROM provision_runs p"
            " WHERE step='_run' AND state='requested' AND NOT EXISTS (SELECT 1 FROM provision_runs q WHERE q.run_id=p.run_id"
            " AND q.step='_run' AND q.state IN ('succeeded','failed'))"
        )


async def test_permission_matrix_for_pause_and_resume(hub):
    t = await make_team(hub)
    await _running(t)
    # a member, a lead of ANOTHER team, an outsider: 403 (never a probe-able 404), and nothing is queued
    for who in ("e1", "e2", "lead_b", "outsider", "noscope"):
        for act in ("pause", "resume"):
            r = await t.call(who, "POST", f"/v1/teams/kg2/{act}")
            assert r.status_code == 403, (who, act, r.status_code)
    assert (await t.call("lead", "POST", "/v1/teams/nope/pause")).status_code == 403
    rows = await hub.db.fetchall(
        "SELECT action FROM provision_runs WHERE step='_run' AND action IN ('pause','resume')"
    )
    assert rows == []
    # the lead of the team: queued, the same run the console button queues
    r = await t.call("lead", "POST", "/v1/teams/kg2/pause", json={})
    assert r.status_code == 202 and r.json()["run"]["action"] == "pause" and not r.json()["noop"]
    # the owner and a hub:teams director keep their power
    await _running(t, "paused")
    assert (await t.call("director", "POST", "/v1/teams/kg2/resume")).status_code == 202
    assert (await t.call("owner", "POST", "/v1/teams/kg2/resume")).status_code == 202


async def test_lead_pause_is_audited_and_idempotent(hub):
    t = await make_team(hub)
    await _running(t)
    r = await t.call("lead", "POST", "/v1/teams/kg2/pause")
    assert r.status_code == 202
    a = await hub.db.fetchone(
        "SELECT agent_id, detail FROM audit_log WHERE action='team.pause' ORDER BY at DESC LIMIT 1"
    )
    assert a["agent_id"] == "kg2-lead-1" and "lead_tool" in a["detail"]
    await _running(t, "paused")  # the host applied it
    r = await t.call(
        "lead", "POST", "/v1/teams/kg2/pause"
    )  # repeating is not an error and queues nothing
    assert r.status_code == 202 and r.json()["noop"] and r.json()["run"] is None
    r = await t.call("lead", "POST", "/v1/teams/kg2/resume")
    assert r.json()["run"]["action"] == "resume"
    await _running(t)
    assert (await t.call("lead", "POST", "/v1/teams/kg2/resume")).json()["noop"]
    # only a running/paused team: a stopped one answers 409, not a silent success
    await _running(t, "stopped")
    assert (await t.call("lead", "POST", "/v1/teams/kg2/pause")).status_code == 409


@with_env
async def test_pause_team_mcp_tool_lead_only(env: Env):
    await setup(env)
    async with env.app.state.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
        # real team members hold work scopes only (the test env gives every local agent hub:teams, which is team-wide power)
        for a in ("kg2-lead-1", "kg2-engineer-1", "stranger"):
            await c.execute(
                "UPDATE agents SET scopes=? WHERE id=?",
                ('["hub:read","hub:send","hub:tasks","hub:rooms","hub:directives"]', a),
            )
    out, err = await call(env, "kg2-engineer-1", "pause_team", team="kg2")
    assert err  # a member
    out, err = await call(env, "stranger", "pause_team", team="kg2")
    assert err
    out, err = await call(env, "kg2-lead-1", "pause_team", team="kg2", reason="Ayman asked in chat")
    assert not err and out == {"team": "kg2", "status": "running", "queued": True, "noop": False}
    a = await env.app.state.db.fetchone(
        "SELECT detail FROM audit_log WHERE action='team.pause' ORDER BY at DESC LIMIT 1"
    )
    assert "Ayman asked in chat" in a["detail"]
    async with env.app.state.db.write() as c:
        await c.execute("UPDATE teams SET status='paused' WHERE id='kg2'")
    await _host_done(env.app.state.db)
    out, err = await call(env, "kg2-lead-1", "resume_team", team="kg2")
    assert not err and out["queued"]


async def test_the_lead_brief_carries_the_pause_rule_but_a_member_brief_does_not(hub):
    from hub.teams import discipline

    await make_team(hub)
    lead = await discipline.brief(hub.db, "kg2-lead-1")
    member = await discipline.brief(hub.db, "kg2-engineer-1")
    assert "pause_team" in lead["text"] and "pause_team" not in member["text"]


# --------------------------------------------------------------------------- the label
def test_label_derivation():
    d = ts.derive
    assert d("running", ["busy", "idle"])["label"] == "Working"
    assert d("running", ["compacting", "idle"])["label"] == "Working"
    assert d("running", ["idle", "idle", "offline"])["label"] == "Idle"
    assert d("running", [])["label"] == "Idle"
    assert d("provisioning", [])["label"] == "Provisioning"
    assert (
        d("stopped", ["busy"])["label"] == "Stopped"
    )  # stale member rows never make a stopped team Working
    assert d("failed", [])["label"] == "Failed" and d("archived", [])["label"] == "Archived"
    p = d("paused", ["idle"], {"reason": "manual", "resume_at": None})
    assert p["label"] == "Paused" and "lead" in p["reason"] and p["resumes_at"] is None
    u = d(
        "running",
        ["paused", "paused"],
        {"reason": "usage 95% of the 5-hour limit", "resume_at": 1800000000.0},
    )
    assert (
        u["label"] == "Paused" and u["resumes_at"].startswith("2027-01-15") and "95%" in u["reason"]
    )
    assert (
        d("running", ["paused", "idle"])["label"] == "Idle"
    )  # one member not paused: not a team pause
    for k in ("working", "idle", "paused", "stopped", "failed", "archived", "provisioning"):
        assert ts.TIPS[k] and d("paused", [])["tip"]


async def test_member_state_pause_note_roundtrip_and_clear(hub):
    t = await make_team(hub)
    await _running(t)
    body = {"host": "mini", "members": [{"agent_id": "kg2-lead-1", "state": "paused", "ctx_pct": 10}],
            "pause": {"reason": "usage 95%", "resume_at": 1800000000}}  # fmt: skip
    assert (
        await t.call("owner", "PUT", "/v1/teams/kg2/member-state", json=body)
    ).status_code == 200
    got = await ts.load_pause(hub.db, "kg2")
    assert got == {"reason": "usage 95%", "resume_at": 1800000000.0}
    body["pause"] = None
    await t.call("owner", "PUT", "/v1/teams/kg2/member-state", json=body)
    assert await ts.load_pause(hub.db, "kg2") is None
