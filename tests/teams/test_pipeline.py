"""Pipeline stages, review, blockers and their notification fan-out (TASK-150, §4–§5)."""

from __future__ import annotations

import json

import pytest

from tests.teams.conftest import WORK, make_team


async def add(t, who="lead", title="Wire the API", **kw):
    r = await t.call(
        who, "POST", "/v1/teams/kg2/tasks", json={"title": title, "details": "do it", **kw}
    )
    assert r.status_code == 201, r.text
    return r.json()


async def stage(t, tid, who="owner"):
    return (await t.call(who, "GET", "/v1/teams/kg2/pipeline")).json()["counts"], tid


async def dms(hub, to, kind=None):
    """Messages in DM rooms addressed to `to` (data.kind filter)."""
    rows = await hub.db.fetchall(
        "SELECT m.body, m.data, m.sender_id FROM messages m JOIN rooms r ON r.id=m.room_id JOIN members x ON x.room_id=r.id AND x.agent_id=? WHERE r.kind='dm' AND m.sender_id != ?",
        (to, to),
    )
    out = [(r["sender_id"], r["body"], json.loads(r["data"] or "null")) for r in rows]
    return [o for o in out if kind is None or (o[2] or {}).get("kind") == kind]


async def test_add_task_and_stage_mapping(hub):
    t = await make_team(hub)
    k = await add(t, assignee="kg2-engineer-1", priority="high", due_at="2030-01-01T00:00:00Z")
    assert (
        k["stage"] == "backlog"
        and k["state"] == "submitted"
        and k["assignee_id"] == "kg2-engineer-1"
        and k["priority"] == "high"
    )
    assert k["team_id"] == "kg2" and k["details"] == "do it" and k["blocker"] is None
    # the assignee was mentioned (woken through the usual doorbell)
    row = await hub.db.fetchone("SELECT mentions FROM messages WHERE id=?", (k["id"],))
    assert "kg2-engineer-1" in json.loads(row["mentions"])
    p = (await t.call("e2", "GET", "/v1/teams/kg2/pipeline")).json()
    assert (
        p["counts"]["backlog"] == 1
        and p["stages"]["backlog"][0]["id"] == k["id"]
        and "details" not in p["stages"]["backlog"][0]
    )
    # permissions and validation
    assert (
        await t.call("outsider", "POST", "/v1/teams/kg2/tasks", json={"title": "x"})
    ).status_code == 404
    assert (
        await t.call("noscope", "POST", "/v1/teams/kg2/tasks", json={"title": "x"})
    ).status_code == 404  # not a member
    for bad in (
        {"title": ""},
        {"title": "x", "assignee": "outsider"},
        {"title": "x", "priority": "asap"},
        {"title": "x", "due_at": "soon"},
        {"title": "x", "directive_id": "ghost"},
    ):
        assert (await t.call("lead", "POST", "/v1/teams/kg2/tasks", json=bad)).status_code in (
            404,
            422,
        ), bad
    assert (await t.call("outsider", "GET", "/v1/teams/kg2/pipeline")).status_code == 404


async def test_moves_review_and_transition_rules(hub):
    t = await make_team(hub)
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    mv = lambda who, st, **kw: t.call(who, "PUT", f"/v1/tasks/{k}/stage", json={"stage": st, **kw})  # noqa: E731
    assert (await mv("e2", "in_progress")).status_code == 403  # assigned to someone else
    assert (await mv("outsider", "in_progress")).status_code == 404
    r = await mv("e1", "in_progress")
    assert (
        r.status_code == 200
        and r.json()["stage"] == "in_progress"
        and r.json()["assignee_id"] == "kg2-engineer-1"
    )
    assert (await mv("e1", "blocked")).status_code == 422
    assert (await mv("e1", "backlog")).status_code == 422  # parking it needs a reason
    assert (await mv("e1", "bogus")).status_code == 422
    assert (await mv("e1", "review")).json()["state"] == "review"
    # review -> in_progress = sent back: the assignee is told by the lead's DM
    assert (await mv("lead", "in_progress", note="add tests")).json()["state"] == "working"
    sent_back = await dms(hub, "kg2-engineer-1", "task_sent_back")
    assert len(sent_back) == 1 and "add tests" in sent_back[0][1]
    assert (await mv("e1", "review")).json()["stage"] == "review"
    assert (await mv("e1", "complete")).json()["outcome"] == "completed"
    assert (await mv("lead", "in_progress")).status_code == 409  # terminal
    # the unassigned task is taken by whoever moves it
    k2 = (await add(t))["id"]
    r = await t.call("e2", "PUT", f"/v1/tasks/{k2}/stage", json={"stage": "in_progress"})
    assert r.json()["assignee_id"] == "kg2-engineer-2"
    # task_update messages were recorded in the team room
    n = await hub.db.fetchone("SELECT COUNT(*) n FROM messages WHERE kind='task_update'")
    assert n["n"] >= 5


async def test_update_task_rest_accepts_review_and_old_flow_unchanged(hub):
    t = await make_team(hub)
    k = (await add(t))["id"]
    assert (await t.call("e1", "POST", f"/v1/tasks/{k}/claim")).status_code == 200
    r = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "review"})
    assert r.status_code == 200
    assert (
        await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "working"})
    ).status_code == 200
    assert (
        await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "completed"})
    ).status_code == 200  # working -> completed still legal
    # a claimed pre-assigned task: only the assignee may claim
    k2 = (await add(t, assignee="kg2-engineer-2"))["id"]
    assert (await t.call("e1", "POST", f"/v1/tasks/{k2}/claim")).status_code == 409
    assert (await t.call("e2", "POST", f"/v1/tasks/{k2}/claim")).status_code == 200
    q = (await t.call("e2", "GET", "/v1/tasks?claimed_by=me")).json()["tasks"]
    assert [x["message_id"] for x in q] == [k2]
    # new filter form of GET /v1/tasks
    rows = (await t.call("e1", "GET", "/v1/tasks?team=kg2&stage=in_progress")).json()["tasks"]
    assert [x["id"] for x in rows] == [k2]
    assert (await t.call("outsider", "GET", "/v1/tasks?team=kg2")).status_code == 404


async def test_block_on_agent_dm_dedupe_and_unblock(hub):
    t = await make_team(hub)
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})

    def blk(who, **kw):
        body = {"on_kind": "agent", "on_id": "kg2-engineer-2", "reason": "need the schema", **kw}
        return t.call(who, "POST", f"/v1/tasks/{k}/block", json=body)

    assert (await blk("e2")).status_code == 403  # not the assignee, not lead
    assert (await blk("outsider")).status_code == 404
    assert (
        await t.call(
            "e1",
            "POST",
            f"/v1/tasks/{k}/block",
            json={"on_kind": "agent", "on_id": "ghost", "reason": "x"},
        )
    ).status_code == 404
    assert (
        await t.call(
            "e1",
            "POST",
            f"/v1/tasks/{k}/block",
            json={"on_kind": "wat", "on_id": "x", "reason": "x"},
        )
    ).status_code == 422
    assert (
        await t.call(
            "e1",
            "POST",
            f"/v1/tasks/{k}/block",
            json={"on_kind": "agent", "on_id": "kg2-engineer-2", "reason": ""},
        )
    ).status_code == 422
    r = await blk("e1")
    assert r.status_code == 200
    j = r.json()
    assert (
        j["stage"] == "blocked"
        and j["state"] == "input_required"
        and j["blocker"]["on_id"] == "kg2-engineer-2"
        and j["notified"] == ["dm:kg2-engineer-2"]
    )
    got = await dms(hub, "kg2-engineer-2", "task_blocked")
    assert (
        len(got) == 1
        and "need the schema" in got[0][1]
        and got[0][2]["task_id"] == k
        and got[0][0] == "kg2-engineer-1"
    )
    # exactly once: a duplicate block is a 409, a re-run of the notifier sends nothing
    assert (await blk("e1")).status_code == 409
    from hub.teams import pipeline

    bid = (await hub.db.fetchone("SELECT id FROM task_blockers WHERE task_id=?", (k,)))["id"]
    assert (
        await pipeline.notify_blocker(hub.db, hub.app.state, await _ctx(hub, "kg2-engineer-1"), bid)
        == []
    )
    assert len(await dms(hub, "kg2-engineer-2", "task_blocked")) == 1
    # cannot finish a blocked task; stage is blocked in the pipeline
    assert (
        await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "completed"})
    ).status_code == 409
    assert (
        await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "complete"})
    ).status_code == 409
    assert (await t.call("e1", "GET", "/v1/teams/kg2/pipeline")).json()["counts"]["blocked"] == 1
    # the agent it is blocked on can unblock; the assignee is told once
    assert (await t.call("e1", "POST", f"/v1/tasks/{k}/unblock")).status_code == 200
    row = await hub.db.fetchone("SELECT resolved_by FROM task_blockers WHERE task_id=?", (k,))
    assert row["resolved_by"] == "kg2-engineer-1"
    assert (await t.call("e1", "POST", f"/v1/tasks/{k}/unblock")).status_code == 409
    assert (await t.call("e1", "GET", "/v1/teams/kg2/pipeline")).json()["counts"][
        "in_progress"
    ] == 1


async def test_unblock_by_blocker_notifies_assignee_once(hub):
    t = await make_team(hub)
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "agent", "on_id": "kg2-engineer-2", "reason": "schema"},
    )
    assert (await t.call("outsider", "POST", f"/v1/tasks/{k}/unblock")).status_code == 404
    r = await t.call("e2", "POST", f"/v1/tasks/{k}/unblock", json={"note": "schema is in docs/"})
    assert (
        r.status_code == 200 and r.json()["stage"] == "in_progress" and r.json()["blocker"] is None
    )
    got = await dms(hub, "kg2-engineer-1", "task_unblocked")
    assert len(got) == 1 and "schema is in docs" in got[0][1]
    assert (await t.call("e2", "POST", f"/v1/tasks/{k}/unblock")).status_code == 409
    assert len(await dms(hub, "kg2-engineer-1", "task_unblocked")) == 1
    # blocking again after an unblock works (a new blocker row)
    assert (
        await t.call(
            "e1",
            "POST",
            f"/v1/tasks/{k}/block",
            json={"on_kind": "agent", "on_id": "kg2-engineer-2", "reason": "again"},
        )
    ).status_code == 200
    assert len(await dms(hub, "kg2-engineer-2", "task_blocked")) == 2


async def test_block_on_team_notifies_its_lead_and_room(hub):
    t = await make_team(hub)
    await hub.make("o2-lead-1", scopes=WORK)  # the other team's lead identity
    other = {
        "id": "o2",
        "name": "Other Team",
        "host": "mini",
        "members": [{"key": "l", "role_title": "Lead", "role_key": "lead", "model": "opus"}],
    }
    assert (await t.call("owner", "POST", "/v1/teams", json=other)).status_code == 201
    await t.call("owner", "POST", "/v1/teams/o2/room/sync")
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    r = await t.call(
        "lead",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "team", "on_id": "o2", "reason": "needs your API"},
    )
    assert r.json()["notified"] == ["dm:o2-lead-1", "room:o2"]
    assert len(await dms(hub, "o2-lead-1", "task_blocked")) == 1
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='o2'"))["room_id"]
    msgs = await hub.db.fetchall(
        "SELECT body, mentions FROM messages WHERE room_id=? AND kind='system'", (room,)
    )
    assert (
        len(msgs) == 1
        and "needs your API" in msgs[0]["body"]
        and "o2-lead-1" in msgs[0]["mentions"]
    )
    assert (await t.call("lead", "POST", f"/v1/tasks/{k}/unblock")).status_code == 200
    bad = (await add(t))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{bad}/stage", json={"stage": "in_progress"})
    assert (
        await t.call(
            "e1",
            "POST",
            f"/v1/tasks/{bad}/block",
            json={"on_kind": "team", "on_id": "ghost", "reason": "x"},
        )
    ).status_code == 404


async def test_block_on_owner_needs_you_ops_and_jarvis(hub, monkeypatch):
    from hub.teams import pipeline

    t = await make_team(hub)
    await hub.make("jarvis-mini", scopes=WORK)
    k = (await add(t, assignee="kg2-engineer-1", title="Pick the DB"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    monkeypatch.setattr(pipeline, "_in_quiet_hours", lambda *a, **k: False)
    r = await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "Neo4j or SQLite?"},
    )
    assert r.status_code == 200 and r.json()["notified"] == ["owner", "jarvis"]
    # Needs-you list: owner only
    items = (await t.call("owner", "GET", "/v1/needs-you")).json()["items"]
    assert [(i["task_id"], i["title"], i["team_id"], i["blocked_by"]) for i in items] == [
        (k, "Pick the DB", "kg2", "kg2-engineer-1")
    ]
    assert (await t.call("lead", "GET", "/v1/needs-you")).status_code == 403
    # an #ops system line with an alert key, and exactly one spoken line to jarvis-mini
    ops = await hub.db.fetchall(
        "SELECT body, data FROM messages WHERE room_id='dm:ayman:system' AND kind='system'"
    )
    assert any(
        "Needs you: Pick the DB" in o["body"] and json.loads(o["data"])["alert"] == f"needs-you:{k}"
        for o in ops
    )
    spoken = await dms(hub, "jarvis-mini", "needs_you")
    assert len(spoken) == 1 and "Neo4j or SQLite?" in spoken[0][1]
    # unblock clears the list
    assert (
        await t.call("owner", "POST", f"/v1/tasks/{k}/unblock", json={"note": "SQLite"})
    ).status_code == 200
    assert (await t.call("owner", "GET", "/v1/needs-you")).json()["items"] == []
    # on_id must be the owner agent
    k2 = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k2}/stage", json={"stage": "in_progress"})
    assert (
        await t.call(
            "e1",
            "POST",
            f"/v1/tasks/{k2}/block",
            json={"on_kind": "owner", "on_id": "kg2-lead-1", "reason": "x"},
        )
    ).status_code == 422


async def test_with_alert_levels_on_jarvis_says_only_a_wait_that_is_now(hub, monkeypatch):
    from hub.messages import attention
    from hub.teams import pipeline

    t = await make_team(hub)
    await hub.make("jarvis-mini", scopes=WORK)
    monkeypatch.setattr(pipeline, "_in_quiet_hours", lambda *a, **k: False)
    monkeypatch.setattr(attention, "LEVEL_DEFAULT", "on", raising=False)  # HUB_ALERT_LEVELS=on
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    body = {"on_kind": "owner", "on_id": "ayman", "reason": "sign in"}
    r = await t.call("e1", "POST", f"/v1/tasks/{k}/block", json=body)
    assert r.json()["notified"] == ["owner"]  # its level is not known yet
    b = await hub.db.fetchone("SELECT id FROM task_blockers WHERE task_id=?", (k,))
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO blocker_passes(blocker_id, task_id, kind, level, minutes, read_by, at)"
            " VALUES (?,?,'sign_in','today',2,'haiku','')",
            (b["id"], k),
        )
    await pipeline.sweep_notifications(hub.db, hub.app.state)
    assert await dms(hub, "jarvis-mini", "needs_you") == []
    async with hub.db.write() as c:
        await c.execute("UPDATE blocker_passes SET level='now' WHERE blocker_id=?", (b["id"],))
    for _ in range(2):
        await pipeline.sweep_notifications(hub.db, hub.app.state)
    assert len(await dms(hub, "jarvis-mini", "needs_you")) == 1


async def test_quiet_hours_queue_the_spoken_line_and_send_it_once_when_they_end(hub, monkeypatch):
    from datetime import UTC, datetime

    from hub.teams import pipeline

    assert pipeline._in_quiet_hours(
        {}, "UTC", datetime(2026, 11, 24, 23, 30, tzinfo=UTC)
    )  # default 23-07
    assert pipeline._in_quiet_hours({}, "UTC", datetime(2026, 11, 24, 3, 0, tzinfo=UTC))
    assert not pipeline._in_quiet_hours({}, "UTC", datetime(2026, 11, 24, 12, 0, tzinfo=UTC))
    assert not pipeline._in_quiet_hours(
        {"quiet_hours": {"start": "01:00", "end": "02:00"}},
        "UTC",
        datetime(2026, 11, 24, 12, 0, tzinfo=UTC),
    )
    assert pipeline._in_quiet_hours(
        {"quiet_hours": {"start": "01:00", "end": "02:00"}},
        "UTC",
        datetime(2026, 11, 24, 1, 30, tzinfo=UTC),
    )
    t = await make_team(hub)
    await hub.make("jarvis-mini", scopes=WORK)
    quiet = {"on": True}
    monkeypatch.setattr(pipeline, "_in_quiet_hours", lambda *a, **k: quiet["on"])
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    r = await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "q"},
    )
    assert r.json()["notified"] == [
        "owner"
    ]  # Needs-you and the owner line still happen at night, the voice line is queued
    assert await dms(hub, "jarvis-mini") == []
    assert (
        await pipeline.sweep_notifications(hub.db, hub.app.state) == 0
    )  # still quiet: nothing, and nothing is lost
    quiet["on"] = False
    assert (
        await pipeline.sweep_notifications(hub.db, hub.app.state) == 1
    )  # quiet hours ended: one line
    assert len(await dms(hub, "jarvis-mini", "needs_you")) == 1
    assert await pipeline.sweep_notifications(hub.db, hub.app.state) == 0  # de-duplicated
    assert len(await dms(hub, "jarvis-mini", "needs_you")) == 1
    # a task unblocked while it was still queued never speaks
    k2 = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k2}/stage", json={"stage": "in_progress"})
    quiet["on"] = True
    await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k2}/block",
        json={"on_kind": "owner", "on_id": "ayman", "reason": "q2"},
    )
    await t.call("owner", "POST", f"/v1/tasks/{k2}/unblock")
    quiet["on"] = False
    assert await pipeline.sweep_notifications(hub.db, hub.app.state) == 0
    assert len(await dms(hub, "jarvis-mini", "needs_you")) == 1


async def test_failed_send_is_retried_and_a_success_is_not(hub, monkeypatch):
    from hub.teams import pipeline

    t = await make_team(hub)
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    real = pipeline._dm
    calls = {"n": 0}

    async def flaky(*a, **kw):
        calls["n"] += 1
        return False if calls["n"] == 1 else await real(*a, **kw)

    monkeypatch.setattr(pipeline, "_dm", flaky)
    r = await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "agent", "on_id": "kg2-engineer-2", "reason": "r"},
    )
    assert r.json()["notified"] == [] and await dms(hub, "kg2-engineer-2", "task_blocked") == []
    row = await hub.db.fetchone("SELECT notified_at FROM task_blockers WHERE task_id=?", (k,))
    assert row["notified_at"] is None  # a failed send is not stamped
    assert await pipeline.sweep_notifications(hub.db, hub.app.state) == 1
    assert len(await dms(hub, "kg2-engineer-2", "task_blocked")) == 1
    assert (
        await pipeline.sweep_notifications(hub.db, hub.app.state) == 0
    )  # a success is never repeated
    assert len(await dms(hub, "kg2-engineer-2", "task_blocked")) == 1


async def test_sweep_resends_only_unsent_notifications(hub):
    from hub.teams import pipeline

    t = await make_team(hub)
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "agent", "on_id": "kg2-engineer-2", "reason": "r"},
    )
    assert await pipeline.sweep_notifications(hub.db, hub.app.state) == 0  # already sent
    await hub.db.conn.execute("UPDATE task_blockers SET notified_at=NULL")
    await hub.db.conn.commit()
    assert await pipeline.sweep_notifications(hub.db, hub.app.state) == 1
    assert await pipeline.sweep_notifications(hub.db, hub.app.state) == 0
    assert (
        len(await dms(hub, "kg2-engineer-2", "task_blocked")) == 2
    )  # the first one plus the retry


async def test_directive_progress_follows_linked_tasks(hub):
    t = await make_team(hub)
    d = (
        await t.call(
            "owner",
            "POST",
            "/v1/directives",
            json={"title": "D", "definition_of_done": "done", "assign": {"team_id": "kg2"}},
        )
    ).json()
    k = (await add(t, assignee="kg2-engineer-1", directive_id=d["id"]))["id"]
    await add(t, title="second", directive_id=d["id"])
    got = (await t.call("owner", "GET", f"/v1/directives/{d['id']}")).json()
    assert got["progress"] == {"done": 0, "total": 2} and {x["stage"] for x in got["tasks"]} == {
        "backlog"
    }
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "complete"})
    assert (await t.call("owner", "GET", f"/v1/directives/{d['id']}")).json()["progress"] == {
        "done": 1,
        "total": 2,
    }


async def _ctx(hub, agent_id):
    from hub.auth.deps import AuthContext

    r = await hub.db.fetchone("SELECT * FROM agents WHERE id=?", (agent_id,))
    return AuthContext(
        agent_id,
        r["kind"],
        r["trust_tier"],
        r["lifecycle"],
        None,
        frozenset(json.loads(r["scopes"])),
        "t",
    )


@pytest.mark.parametrize("path", ["/v1/tasks/x/stage", "/v1/tasks/x/block", "/v1/tasks/x/unblock"])
async def test_unauthenticated_and_unknown_task(hub, path):
    t = await make_team(hub)
    assert (await hub.client.post(path, json={})).status_code in (401, 405) or (
        await hub.client.put(path, json={})
    ).status_code == 401
    assert (
        await t.call(
            "owner",
            "PUT" if path.endswith("stage") else "POST",
            path,
            json={"stage": "review", "on_kind": "owner", "on_id": "ayman", "reason": "r"},
        )
    ).status_code == 404


async def test_owner_or_lead_moving_an_unassigned_task_assigns_it(hub):
    t = await make_team(hub)
    lead_id = (await t.call("owner", "GET", "/v1/teams/kg2")).json()["lead_agent_id"]
    # owner (not a member) takes an UNASSIGNED backlog task: it goes to the team lead, audited
    k = (await add(t))["id"]
    row = await hub.db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (k,))
    assert row["assignee_id"] is None
    r = await t.call("owner", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stage"] == "in_progress" and body["assignee_id"] == lead_id
    row = await hub.db.fetchone(
        "SELECT detail FROM audit_log WHERE action='task.stage' AND target=? ORDER BY at DESC", (k,)
    )
    d = json.loads(row["detail"])
    assert d["rule"] == "assigned_to_team_lead" and d["assigned_to"] == lead_id
    # an admin (also not a member) gets the same rule
    k2 = (await add(t))["id"]
    r = await t.call("admin", "PUT", f"/v1/tasks/{k2}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200 and r.json()["assignee_id"] == lead_id
    # the lead moving an unassigned task takes it itself
    k3 = (await add(t))["id"]
    r = await t.call("lead", "PUT", f"/v1/tasks/{k3}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200 and r.json()["assignee_id"] == lead_id
    # members keep today's rule: they take it themselves; an assigned task stays assigned to its owner
    k4 = (await add(t))["id"]
    r = await t.call("e1", "PUT", f"/v1/tasks/{k4}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200 and r.json()["assignee_id"] == "kg2-engineer-1"
    k5 = (await add(t, assignee="kg2-engineer-2"))["id"]
    assert (
        await t.call("e1", "PUT", f"/v1/tasks/{k5}/stage", json={"stage": "in_progress"})
    ).status_code == 403
    r = await t.call("owner", "PUT", f"/v1/tasks/{k5}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200 and r.json()["assignee_id"] == "kg2-engineer-2"  # not reassigned
    # a non-member without cross-team power still cannot (404: the team is not visible to them)
    k6 = (await add(t))["id"]
    assert (
        await t.call("outsider", "PUT", f"/v1/tasks/{k6}/stage", json={"stage": "in_progress"})
    ).status_code == 404


async def test_a_stage_move_that_assigns_a_card_rings_and_a_plain_start_does_not(hub):
    from hub.delivery import notices

    t = await make_team(hub)
    lead_id = (await t.call("owner", "GET", "/v1/teams/kg2")).json()["lead_agent_id"]

    async def rung(task_id: str) -> set[str]:
        row = await hub.db.fetchone(
            "SELECT seq FROM messages WHERE kind='task_update'"
            " AND json_extract(data,'$.task')=? ORDER BY seq DESC LIMIT 1",
            (task_id,),
        )
        return await notices.audience(hub.db, row["seq"])

    # the owner moves an unassigned card: the lead it now belongs to is told
    k = (await add(t))["id"]
    r = await t.call("owner", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200, r.text
    assert lead_id in await rung(k)
    # an assignee starting their own card is progress: nobody
    mine = (await add(t, assignee="kg2-engineer-1"))["id"]
    r = await t.call("e1", "PUT", f"/v1/tasks/{mine}/stage", json={"stage": "in_progress"})
    assert r.status_code == 200, r.text
    assert await rung(mine) == set()


async def test_owner_moving_an_unassigned_task_on_a_team_without_a_lead_is_409(hub):
    t = await make_team(hub)
    k = (await add(t))["id"]
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET lead_agent_id=NULL WHERE id='kg2'")
    r = await t.call("owner", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    assert r.status_code == 409 and "no lead" in r.text
    row = await hub.db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (k,))
    assert row["assignee_id"] is None  # nothing was assigned or moved
    row = await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (k,))
    assert row["state"] == "submitted"  # still backlog


def test_quiet_hours_none_is_start_equals_end_and_never_quiet():
    """TASK-164: the wizard's "None (speak any time)" is {start == end}: never quiet, at any hour and in any zone."""
    from datetime import UTC, datetime

    from hub.teams import pipeline

    none = {"quiet_hours": {"start": "00:00", "end": "00:00"}}
    for h in range(24):
        assert not pipeline._in_quiet_hours(none, "UTC", datetime(2026, 11, 24, h, 30, tzinfo=UTC))
        assert not pipeline._in_quiet_hours(
            none, "Asia/Dubai", datetime(2026, 11, 24, h, 30, tzinfo=UTC)
        )
    assert pipeline._in_quiet_hours(
        {}, "UTC", datetime(2026, 11, 24, 3, 0, tzinfo=UTC)
    )  # the default window still applies


@pytest.mark.parametrize("dm_sent", [True, False])
async def test_a_block_reaches_its_target_exactly_once(hub, monkeypatch, dm_sent):
    """NOTICE-NOISE-2: the DM, and then not the task_update as well; when the DM cannot be sent, the update."""
    from hub.delivery import notices
    from hub.delivery import tasks as dtasks
    from hub.teams import pipeline

    t = await make_team(hub)
    lead_id = (await t.call("owner", "GET", "/v1/teams/kg2")).json()["lead_agent_id"]
    k = (await add(t, assignee="kg2-engineer-1"))["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})

    async def newest() -> int:
        row = await hub.db.fetchone(
            "SELECT seq FROM messages WHERE kind='task_update' ORDER BY seq DESC LIMIT 1"
        )
        return row["seq"]

    if not dm_sent:

        async def no_dm(*a, **kw):
            return False

        monkeypatch.setattr(pipeline, "_dm", no_dm)
    at_announce: list[set[str]] = []
    announce = dtasks._announce

    async def spy(db, notifier, actor, posted):
        at_announce.append(await notices.audience(db, posted["seq"]))
        await announce(db, notifier, actor, posted)

    monkeypatch.setattr(dtasks, "_announce", spy)
    r = await t.call(
        "e1",
        "POST",
        f"/v1/tasks/{k}/block",
        json={"on_kind": "agent", "on_id": lead_id, "reason": "need the deploy"},
    )
    assert r.status_code == 200, r.text
    assert len(await dms(hub, lead_id, "task_blocked")) == int(dm_sent)
    # already so when the update is announced, so no push client sees both
    assert [lead_id in who for who in at_announce] == [not dm_sent]
    assert (lead_id in await notices.audience(hub.db, await newest())) is not dm_sent
    # another state whose note merely starts the same way is never withheld
    for state in ("failed", "canceled"):
        async with hub.db.write() as c:
            await dtasks._record_update(
                c, k, "kg2-engineer-1", state, "blocked on x, dropped", None
            )
        assert lead_id in await notices.audience(hub.db, await newest()), state
