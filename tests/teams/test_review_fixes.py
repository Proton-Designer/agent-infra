"""Fixes from eng3's review of TASK-150 and eng2's review of TASK-151: capped lists, bus overflow, voice retry bounds, block targets,
upload cap, home_dir, archive/delete runs."""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.mcp.conftest import Env, with_env
from tests.teams.conftest import WORK, make_team, spec
from tests.teams.test_pipeline import add, dms
from tests.teams.test_teams_mcp import call, setup


@with_env
async def test_mcp_list_pipeline_never_hides_active_stages_behind_a_long_backlog(env: Env):
    await setup(env)
    room = (await env.app.state.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    async with (
        env.app.state.db.write() as c
    ):  # 70 backlog tasks straight into the tables (the per-agent send limit stops 70 tool calls)
        for i in range(70):
            ts = f"2026-11-24T00:00:{i % 60:02d}.000Z"
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,?,?,?)",
                (f"bk{i:03d}", room, "kg2-lead-1", "task", f"backlog {i}", ts),
            )
            await c.execute(
                "INSERT INTO tasks(message_id, team_id, title, updated_at) VALUES (?,?,?,?)",
                (f"bk{i:03d}", "kg2", f"backlog {i}", ts),
            )
    a, _ = await call(
        env,
        "kg2-lead-1",
        "add_pipeline_task",
        team="kg2",
        title="active one",
        assignee="kg2-engineer-1",
    )
    await call(env, "kg2-engineer-1", "move_task", task_id=a["id"], stage="in_progress")
    b, _ = await call(
        env,
        "kg2-lead-1",
        "add_pipeline_task",
        team="kg2",
        title="stuck one",
        assignee="kg2-engineer-2",
    )
    await call(env, "kg2-engineer-2", "move_task", task_id=b["id"], stage="in_progress")
    await call(env, "kg2-engineer-2", "block_task", task_id=b["id"], on="ayman", reason="decide")
    out, err = await call(env, "kg2-engineer-1", "list_pipeline", team="kg2")
    assert not err
    stages = [t["stage"] for t in out["tasks"]]
    assert stages[0] == "in_progress" and "blocked" in stages  # active and stuck work come first
    assert stages.count("backlog") == 25 and out["truncated"] == {
        "backlog": 45
    }  # capped per stage, and it says so
    assert out["counts"]["backlog"] == 70
    only, _ = await call(env, "kg2-engineer-1", "list_pipeline", team="kg2", stage="blocked")
    assert [t["id"] for t in only["tasks"]] == [b["id"]] and only["truncated"] == {}


async def test_slow_bus_subscriber_gets_a_resync_and_the_provision_stream_ends(hub):
    from hub.teams import common as cm
    from hub.teams import provision

    t = await make_team(hub)
    run = (await t.call("owner", "GET", "/v1/teams/kg2/provision-runs")).json()["runs"][0]["id"]
    await t.call("director", "POST", f"/v1/provision-runs/{run}/claim")
    from tests.teams.test_teams import _ctx

    gen = provision.stream(hub.db, await _ctx(hub, "ayman"), "kg2", run)
    assert (await gen.__anext__())[0] == "run"
    reader = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0.01)
    q = next(iter(cm.BUS._subs))  # the stream's queue: fill it as a stalled consumer would
    for i in range(600):
        cm.BUS.publish("provision.step", {"run_id": "other", "i": i})
    got = await asyncio.wait_for(reader, 2)
    assert got[0] == "resync"  # not silence: the stream says it lost events and ends
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()
    assert q not in cm.BUS._subs  # and the subscriber is gone
    # a healthy subscriber is untouched
    ok = cm.BUS.open()
    cm.BUS.publish("x", {})
    assert ok.get_nowait()[0] == "x"
    cm.BUS.close(ok)


async def test_voice_retry_is_bounded_by_attempts_and_age(hub, monkeypatch):
    from hub.teams import pipeline

    t = await make_team(hub)
    await hub.make("jarvis-mini", scopes=WORK)
    monkeypatch.setattr(pipeline, "_in_quiet_hours", lambda *a, **k: False)

    async def failing(db, state, ctx, to, text, data):
        return False if to == "jarvis-mini" else True

    real = pipeline._dm
    monkeypatch.setattr(pipeline, "_dm", failing)
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "q"},
    )
    for _ in range(8):  # the sweep runs every minute: it must give up after 5 attempts in total
        await pipeline.sweep_notifications(hub.db, hub.app.state)
    row = await hub.db.fetchone(
        "SELECT voice_attempts, voice_notified_at FROM task_blockers WHERE task_id=?", (k,)
    )
    assert row["voice_attempts"] == pipeline.VOICE_MAX_ATTEMPTS and row["voice_notified_at"] is None
    monkeypatch.setattr(pipeline, "_dm", real)
    await pipeline.sweep_notifications(hub.db, hub.app.state)
    assert await dms(hub, "jarvis-mini") == []  # spent attempts: never spoken later as if new
    # age: an old blocker is never spoken, even with attempts left
    k2 = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k2}/stage", json={"stage": "in_progress"})
    monkeypatch.setattr(pipeline, "_in_quiet_hours", lambda *a, **k: True)
    await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k2}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "old"},
    )
    await hub.db.conn.execute(
        "UPDATE task_blockers SET created_at='2020-01-01T00:00:00.000Z' WHERE task_id=?", (k2,)
    )
    await hub.db.conn.commit()
    monkeypatch.setattr(pipeline, "_in_quiet_hours", lambda *a, **k: False)
    assert await pipeline.sweep_notifications(hub.db, hub.app.state) == 0
    assert await dms(hub, "jarvis-mini") == []


async def test_block_targets_any_live_non_service_agent_or_team_but_rate_limited(hub):
    """Ayman: 'blocked on another agent, another team, or me'. Target must exist and be live, not a service identity;
    notifications are limited to 3 per hour per (blocking agent, target), refusals audited."""
    from hub.agents import service

    t = await make_team(hub)
    other = {
        "id": "zz",
        "name": "Other Team",
        "host": "mini",
        "members": [{"key": "l", "role_title": "L", "role_key": "lead", "model": "opus"}],
    }
    assert (await t.call("owner", "POST", "/v1/teams", json=other)).status_code == 201
    await service.create_permanent(
        hub.db, "t", id="voice-1", kind="voice", tier="local", scopes=["hub:read"]
    )
    await service.create_permanent(
        hub.db, "t", id="gone-agent", kind="claude_code", tier="local", scopes=["hub:read"]
    )
    await service.revoke(hub.db, "t", "gone-agent")
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})

    def blk(on_kind, on_id):
        return t.call(
            "e1",
            "POST",
            f"/v1/tasks/{k}/block",
            json={"on_kind": on_kind, "on_id": on_id, "reason": "r"},
        )

    async def unblock():
        assert (await t.call("e1", "POST", f"/v1/tasks/{k}/unblock")).status_code == 200

    # refused with 404 and nothing created: missing, revoked, a voice/system service identity, an archived or missing team
    for kind, oid in (
        ("agent", "ghost"),
        ("agent", "gone-agent"),
        ("agent", "voice-1"),
        ("agent", "system"),
        ("team", "ghost"),
    ):
        assert (await blk(kind, oid)).status_code == 404, (kind, oid)
    assert not await hub.db.fetchone("SELECT 1 FROM task_blockers WHERE task_id=?", (k,))
    # wanted: another team's agent, a stranger agent, another team, the owner
    for kind, oid in (
        ("agent", "outsider"),
        ("agent", "kg2-engineer-2"),
        ("team", "zz"),
        ("owner", "ayman"),
    ):
        assert (await blk(kind, oid)).status_code == 200, (kind, oid)
        await unblock()
    # the 3-per-hour limit counts per (blocking agent, target): outsider has had 1, so two more pass and the 4th is refused
    for _ in range(2):
        assert (await blk("agent", "outsider")).status_code == 200
        await unblock()
    r = await blk("agent", "outsider")
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"
    assert len(await dms(hub, "outsider", "task_blocked")) == 3  # nobody was woken a 4th time
    assert (
        await blk("agent", "kg2-engineer-2")
    ).status_code == 200  # another target is its own budget
    await unblock()
    assert await hub.db.fetchone(
        "SELECT 1 FROM audit_log WHERE action='task.block_limited' AND agent_id='kg2-engineer-1'"
    )
    # the owner is not throttled; an hour later the budget is back
    await hub.db.conn.execute(
        "UPDATE task_blockers SET created_at='2020-01-01T00:00:00.000Z' WHERE on_id='outsider'"
    )
    await hub.db.conn.commit()
    assert (await blk("agent", "outsider")).status_code == 200


async def test_duplicate_team_id_or_name_is_a_409(hub):
    t = await make_team(hub)
    r = await t.call("owner", "POST", "/v1/teams", json=spec())
    assert r.status_code == 409 and r.json()["detail"]["code"] == "conflict"
    r = await t.call("owner", "POST", "/v1/teams?dry_run=true", json=spec())
    assert r.status_code == 409  # a dry run says the same as the real call
    r = await t.call("owner", "POST", "/v1/teams", json=spec(id="kg3"))  # same name, new id
    assert r.status_code == 409
    assert (
        await t.call("owner", "POST", "/v1/teams", json=spec(id="kg3", name="Knowledge Graph 3"))
    ).status_code == 201
    # a malformed team is still 422, not 409
    assert (await t.call("owner", "POST", "/v1/teams", json=spec(color="mauve"))).status_code == 422


async def test_upload_size_is_checked_before_anything_is_parsed(hub):
    t = await make_team(hub)
    boundary = "xXx"
    ct = {"content-type": f"multipart/form-data; boundary={boundary}"}
    big = (
        b"--xXx\r\nContent-Disposition: form-data; name=file; filename=a.txt\r\n\r\n"
        + b"a" * (11 * 1024 * 1024)
        + b"\r\n--xXx--\r\n"
    )
    r = await hub.client.post("/v1/teams/kg2/files", headers={**t.h("e1"), **ct}, content=big)
    assert r.status_code == 413
    r = await hub.client.post("/v1/teams/kg2/files", headers={**t.h("outsider"), **ct}, content=big)
    assert r.status_code == 404  # authorised first: an outsider learns nothing and costs nothing
    assert (
        await hub.client.post(
            "/v1/teams/kg2/files", headers=t.h("e1"), files={"nofile": ("a.md", b"x")}
        )
    ).status_code == 422
    assert (
        await hub.client.post(
            "/v1/teams/kg2/files", headers=t.h("e1"), files={"file": ("a.md", b"# ok")}
        )
    ).status_code == 201


async def test_home_dir_and_member_id_rules(hub):
    t = await make_team(hub)
    for bad in (
        "/Users/x/dev/new/../../../etc/zz",
        "relative/dir",
        "/Users/x/dev/a\x00b",
        "/" + "a" * 401,
    ):
        assert (
            await t.call("owner", "PATCH", "/v1/teams/kg2", json={"home_dir": bad})
        ).status_code == 422, bad
        assert (
            await t.call(
                "owner",
                "POST",
                "/v1/teams",
                json={
                    "id": "zz",
                    "name": "Z",
                    "host": "mini",
                    "home_dir": bad,
                    "members": [
                        {"key": "l", "role_title": "L", "role_key": "lead", "model": "opus"}
                    ],
                },
            )
        ).status_code == 422
    assert (
        await t.call("owner", "PATCH", "/v1/teams/kg2", json={"home_dir": "/Users/x/dev/kg2-new"})
    ).status_code == 200
    r = await t.call(
        "owner",
        "POST",
        "/v1/teams/kg2/members",
        json={
            "agent_id": "someone-else-1",
            "role_title": "x",
            "parent_agent_id": "kg2-lead-1",
            "model": "opus",
        },
    )
    assert r.status_code == 422 and "slug" in r.text


async def test_archive_and_delete_runs_complete_only_when_the_host_finishes(hub):
    t = await make_team(hub)
    first = (await t.call("owner", "GET", "/v1/teams/kg2/provision-runs")).json()["runs"][0]["id"]
    await t.call("director", "POST", f"/v1/provision-runs/{first}/claim")
    await t.call(
        "director", "POST", f"/v1/provision-runs/{first}/finish", json={"state": "succeeded"}
    )  # provisioned for real
    # delete needs confirm; plain archive creates a run and changes nothing yet
    assert (await t.call("owner", "DELETE", "/v1/teams/kg2?delete_files=1")).status_code == 422
    assert (await t.call("e1", "DELETE", "/v1/teams/kg2")).status_code == 403
    r = await t.call("owner", "DELETE", "/v1/teams/kg2")
    assert r.status_code == 202
    run = r.json()["run"]
    assert (
        run["action"] == "archive"
        and run["options"] == {"confirm_delete": False}
        and run["state"] == "requested"
    )
    team = (await t.call("owner", "GET", "/v1/teams/kg2")).json()
    assert (
        team["status"] == "running" and len(team["members"]) == 3
    )  # members stay: the host reads them from the spec
    assert (
        await t.call("owner", "DELETE", "/v1/teams/kg2")
    ).status_code == 409  # one waiting run is enough
    spec = (await t.call("director", "GET", f"/v1/provision-runs/{run['id']}/spec")).json()
    assert len(spec["members"]) == 3 and spec["run"]["options"] == {"confirm_delete": False}
    assert (
        await t.call("director", "POST", f"/v1/provision-runs/{run['id']}/claim")
    ).status_code == 200
    # a failed teardown leaves the team failed, not archived, members kept (retryable)
    assert (
        await t.call(
            "director",
            "POST",
            f"/v1/provision-runs/{run['id']}/finish",
            json={"state": "failed", "detail": "revoke"},
        )
    ).status_code == 200
    team = (await t.call("owner", "GET", "/v1/teams/kg2")).json()
    assert team["status"] == "failed" and len(team["members"]) == 3
    r2 = await t.call("owner", "DELETE", "/v1/teams/kg2?delete_files=1&confirm=1")
    assert (
        r2.status_code == 202
        and r2.json()["run"]["action"] == "delete"
        and r2.json()["run"]["options"] == {"confirm_delete": True}
    )
    rid = r2.json()["run"]["id"]
    await t.call("director", "POST", f"/v1/provision-runs/{rid}/claim")
    fin = await t.call(
        "director",
        "POST",
        f"/v1/provision-runs/{rid}/finish",
        json={"state": "succeeded", "team_status": "archived"},
    )
    assert fin.status_code == 200
    row = await hub.db.fetchone("SELECT status FROM teams WHERE id='kg2'")
    assert row["status"] == "archived"
    assert (
        await hub.db.fetchone(
            "SELECT COUNT(*) n FROM team_members WHERE team_id='kg2' AND removed_at IS NULL"
        )
    )["n"] == 0
    room = await hub.db.fetchone("SELECT archived_at FROM rooms WHERE name='team-kg2'")
    assert room["archived_at"]
    assert (await t.call("owner", "DELETE", "/v1/teams/kg2")).status_code == 409  # already archived
    _ = json
