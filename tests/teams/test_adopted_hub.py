"""TASK-173 hub side: creating an ADOPTED team (existing tmux session, member windows and agent ids), its guards (no lifecycle runs, archive
without a host run) and the spec the host reads."""

from __future__ import annotations

from tests.teams.conftest import spec


def adopted(**kw):
    members = [
        {"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus", "effort": "high", "agent_id": "lead-x", "window": "lead"},
        {"key": "e1", "role_title": "Engineer 1 (Agent Hub)", "role_key": "engineer", "model": "sonnet", "effort": "high", "parent_key": "lead", "agent_id": "agent-hub-eng1", "window": "eng1"},
    ]  # fmt: skip
    d = spec(id="agent-hub", name="Agent Hub", home_dir="/Users/x/dev/agent-infra", members=members)
    d.update({"mode": "adopted", "tmux_session": "agent-infra", **kw})
    return d


async def test_create_adopted_records_mode_session_member_ids_and_window_targets(hub):
    await hub.make("lead-x")
    c, h = hub.client, hub.h(hub.admin)
    r = await c.post("/v1/teams", headers=h, json=adopted())
    assert r.status_code in (200, 201), r.text
    t = (await c.get("/v1/teams/agent-hub", headers=h)).json()
    assert (
        t["mode"] == "adopted"
        and t["tmux_session"] == "agent-infra"
        and t["lead_agent_id"] == "lead-x"
    )
    assert {m["agent_id"]: m["tmux_target"] for m in t["members"]} == {
        "lead-x": "agent-infra:lead",
        "agent-hub-eng1": "agent-infra:eng1",
    }
    spec_payload = (
        await c.get(f"/v1/provision-runs/{r.json()['run']['id']}/spec", headers=h)
    ).json()
    assert spec_payload["team"]["mode"] == "adopted" and {
        m["agent_id"]: m["agent_ready"] for m in spec_payload["members"]
    } == {"lead-x": True, "agent-hub-eng1": False}


async def test_adopted_validation_needs_session_ids_windows_and_no_member_stolen_from_another_team(
    hub,
):
    c, h = hub.client, hub.h(hub.admin)
    bad = [adopted(tmux_session=""), adopted(mode="weird")]
    nowin = adopted()
    nowin["members"][1]["window"] = ""
    noid = adopted()
    noid["members"][1].pop("agent_id")
    for b in (*bad, nowin, noid):
        assert (await c.post("/v1/teams", headers=h, json=b)).status_code == 422, b
    assert (await c.post("/v1/teams", headers=h, json=adopted())).status_code in (200, 201)
    again = adopted(id="agent-hub-2", name="Agent Hub 2")
    r = await c.post("/v1/teams", headers=h, json=again)
    assert r.status_code == 422 and "already belongs" in r.text


async def test_adopted_team_has_no_host_lifecycle_and_archives_without_a_run(hub):
    c, h = hub.client, hub.h(hub.admin)
    assert (await c.post("/v1/teams", headers=h, json=adopted())).status_code in (200, 201)
    async with hub.db.write() as w:
        await w.execute("UPDATE teams SET status='running' WHERE id='agent-hub'")
    for action in ("stop", "start"):
        r = await c.post(f"/v1/teams/agent-hub/{action}", headers=h)
        assert r.status_code == 409 and "adopted" in r.text, action
    row = await hub.db.fetchone("SELECT status FROM teams WHERE id='agent-hub'")
    assert row is not None and row["status"] == "running"
    r = await c.delete("/v1/teams/agent-hub", headers=h)
    assert (
        r.status_code == 204
    )  # archived at once: no archive run for the host, so no windows stopped and no identity revoked
    runs = await hub.db.fetchall(
        "SELECT action FROM provision_runs WHERE team_id='agent-hub' AND step='_run'"
    )
    assert [x["action"] for x in runs] == ["create"]


async def test_managed_creation_is_unchanged_and_defaults_to_managed(hub):
    c, h = hub.client, hub.h(hub.admin)
    r = await c.post("/v1/teams", headers=h, json=spec())
    assert r.status_code in (200, 201)
    t = (await c.get("/v1/teams/kg2", headers=h)).json()
    assert t["mode"] == "managed" and t["tmux_session"] is None


async def test_lead_pauses_and_resumes_an_adopted_team_without_a_run(hub):
    """TASK-196 (eng1 SHOULD 1): pause_team/resume_team on an adopted team set the hub status + pause note (no supervisor run, no PAUSE
    file), so the card says Paused; the host's member-state reports do not wipe the note."""
    from hub.teams import status as ts

    lead_tok = await hub.make(
        "lead-x", scopes=["hub:read", "hub:send", "hub:tasks", "hub:directives"]
    )
    c, h = hub.client, hub.h(hub.admin)
    assert (await c.post("/v1/teams", headers=h, json=adopted())).status_code in (200, 201)
    async with hub.db.write() as w:
        await w.execute("UPDATE teams SET status='running' WHERE id='agent-hub'")
    lead = hub.h(lead_tok)  # the REAL lead (work scopes only), not the owner
    r = await c.post("/v1/teams/agent-hub/pause", headers=lead)
    assert r.status_code == 202 and r.json()["run"] is None and not r.json()["noop"], r.text
    row = await hub.db.fetchone("SELECT status FROM teams WHERE id='agent-hub'")
    assert row is not None and row["status"] == "paused"
    paused = await ts.load_pause(hub.db, "agent-hub")
    assert paused is not None and paused["reason"]
    # the host keeps observing: a report with no pause note must not wipe the lead's
    members = [{"agent_id": "lead-x", "state": "idle", "ctx_pct": 5}]
    await c.put(
        "/v1/teams/agent-hub/member-state",
        headers=h,
        json={"host": "mini", "members": members, "pause": None},
    )
    assert await ts.load_pause(hub.db, "agent-hub") is not None
    assert (await c.post("/v1/teams/agent-hub/pause", headers=lead)).json()["noop"]
    r = await c.post("/v1/teams/agent-hub/resume", headers=lead)
    assert r.status_code == 202 and r.json()["run"] is None
    row = await hub.db.fetchone("SELECT status FROM teams WHERE id='agent-hub'")
    assert row is not None and row["status"] == "running"
    assert await ts.load_pause(hub.db, "agent-hub") is None
    runs = await hub.db.fetchall(
        "SELECT action FROM provision_runs WHERE team_id='agent-hub' AND step='_run'"
    )
    assert [x["action"] for x in runs] == ["create"]  # nothing was queued for the host
    a = await hub.db.fetchone(
        "SELECT detail FROM audit_log WHERE action='team.pause' ORDER BY at DESC LIMIT 1"
    )
    assert "adopted" in a["detail"]
