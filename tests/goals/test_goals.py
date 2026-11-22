"""Goals data model, REST and MCP (TASK-043, docs/70-control-center.md section 5): permission matrix,
progress, pointers-only refs, audit, tier-limited reads."""

from __future__ import annotations

import json

import pytest

from hub.auth.deps import AuthContext
from hub.db.util import now
from hub.goals import service
from hub.rooms.errors import HubError
from tests.delivery.conftest import add_message
from tests.mcp.conftest import Env, with_env

DRIVE = "1AbCdEfGhIjKlMnOpQ"


async def agents(hub):
    return {
        "owner": hub.admin,
        "local": await hub.make("loc", tier="local"),  # holds hub:goals by default
        "local_nogoals": await hub.make(
            "loc2", tier="local", scopes=["hub:read", "hub:send", "hub:tasks"]
        ),
        "public": await hub.make("pub", tier="public"),
        "external": await hub.make("ext", tier="external"),
    }


async def goal(hub, tok, **kw):
    r = await hub.client.post("/v1/goals", headers=hub.h(tok), json={"title": "Ship v1", **kw})
    assert r.status_code == 201, r.text
    return r.json()


async def test_the_scope_exists_and_only_owner_and_local_tiers_can_hold_it():
    from hub.auth import scopes as sc

    assert "hub:goals" in sc.ALL_SCOPES
    assert "hub:goals" in sc.TIER_MAX_SCOPES["owner"] and "hub:goals" in sc.TIER_MAX_SCOPES["local"]
    assert "hub:goals" not in sc.TIER_MAX_SCOPES["public"]
    assert "hub:goals" not in sc.TIER_MAX_SCOPES["external"]
    assert "hub:goals" not in sc.SESSION_DEFAULT_SCOPES


async def test_create_needs_the_scope_and_the_matrix_holds(hub):
    t = await agents(hub)
    body = {"title": "Ship v1"}
    codes = {}
    for who, tok in t.items():
        r = await hub.client.post("/v1/goals", headers=hub.h(tok), json=body)
        codes[who] = r.status_code
    assert codes == {
        "owner": 201, "local": 201, "local_nogoals": 403, "public": 403, "external": 403,
    }  # fmt: skip
    # the scope alone is not enough: a public token forced to carry it still cannot (tier gate)
    ctx = AuthContext(
        "pub", "x", "public", "permanent", None, frozenset({"hub:goals", "hub:read"}), "t"
    )
    with pytest.raises(HubError) as e:
        await service.create_goal(hub.db, ctx, "x")
    assert e.value.status_code == 403


async def test_create_get_list_update_and_audit(hub):
    t = await agents(hub)
    g = await goal(hub, t["local"], why="because", target_date="2026-12-31", brain_refs=[DRIVE])
    assert g["status"] == "active" and g["owner_id"] == "loc" and g["brain_refs"] == [DRIVE]
    assert g["progress"] == {"done": 0, "total": 0} and g["tasks"] == []
    r = await hub.client.patch(
        f"/v1/goals/{g['id']}", headers=hub.h(t["owner"]), json={"status": "paused", "why": None}
    )
    assert r.status_code == 200 and r.json()["status"] == "paused" and r.json()["why"] is None
    lst = await hub.client.get("/v1/goals?status=paused", headers=hub.h(t["local"]))
    assert [x["id"] for x in lst.json()["goals"]] == [g["id"]]
    assert (await hub.client.get("/v1/goals?status=active", headers=hub.h(t["local"]))).json()[
        "goals"
    ] == []
    actions = [r["action"] for r in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "goal.create" in actions and "goal.update" in actions


async def test_validation_and_pointers_only(hub):
    t = await agents(hub)
    h = hub.h(t["local"])
    bad = [
        {"title": ""}, {"title": "x" * 201}, {"title": "a", "target_date": "tomorrow"},
        {"title": "a", "brain_refs": ["not a drive id!"]},
        {"title": "a", "brain_refs": ["# Note body\n" + "text " * 40]},  # a note body is not a pointer
        {"title": "a", "brain_refs": [DRIVE] * 21}, {"title": "a", "owner_id": "nobody"},
    ]  # fmt: skip
    for b in bad:
        r = await hub.client.post("/v1/goals", headers=h, json=b)
        assert r.status_code in (404, 422), b
    g = await goal(hub, t["local"])
    for b in ({"status": "bogus"}, {}, {"title": None}, {"owner_id": "nobody"}):
        r = await hub.client.patch(f"/v1/goals/{g['id']}", headers=h, json=b)
        assert r.status_code in (404, 422), b
    assert (
        await hub.client.patch("/v1/goals/nope", headers=h, json={"why": "x"})
    ).status_code == 404


async def test_link_progress_and_unlink(hub):
    t = await agents(hub)
    g = await goal(hub, t["local"])
    await hub.make("worker", tier="local")
    mids = []
    for _ in range(3):
        mid, _ = await add_message(hub, "loc", kind="task", task=True)
        mids.append(mid)
        r = await hub.client.put(f"/v1/goals/{g['id']}/tasks/{mid}", headers=hub.h(t["local"]))
        assert r.status_code == 200 and r.json() == {"message_id": mid, "goal_id": g["id"]}
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='completed' WHERE message_id=?", (mids[0],))
        await c.execute("UPDATE tasks SET state='canceled' WHERE message_id=?", (mids[1],))
    got = (await hub.client.get(f"/v1/goals/{g['id']}", headers=hub.h(t["local"]))).json()
    assert got["progress"]["done"] == 1 and got["progress"]["total"] == 2  # canceled does not count
    assert {x["message_id"] for x in got["tasks"]} == set(mids)
    assert all(
        set(x) == {"message_id", "state", "assignee_id", "updated_at"} for x in got["tasks"]
    )  # no text
    # unlink only from the goal it is linked to
    other = await goal(hub, t["local"], title="Other")
    r = await hub.client.delete(
        f"/v1/goals/{other['id']}/tasks/{mids[2]}", headers=hub.h(t["local"])
    )
    assert r.status_code == 404
    r = await hub.client.delete(f"/v1/goals/{g['id']}/tasks/{mids[2]}", headers=hub.h(t["local"]))
    assert r.status_code == 200 and r.json()["goal_id"] is None
    row = await hub.db.fetchone("SELECT goal_id FROM tasks WHERE message_id=?", (mids[2],))
    assert row["goal_id"] is None
    assert (
        await hub.client.put(f"/v1/goals/{g['id']}/tasks/nope", headers=hub.h(t["local"]))
    ).status_code == 404
    assert (
        await hub.client.put(f"/v1/goals/nope/tasks/{mids[0]}", headers=hub.h(t["local"]))
    ).status_code == 404
    for who in ("local_nogoals", "public", "external"):
        r = await hub.client.put(f"/v1/goals/{g['id']}/tasks/{mids[2]}", headers=hub.h(t[who]))
        assert r.status_code == 403, who
    assert "goal.link_task" in [
        r["action"] for r in await hub.db.fetchall("SELECT action FROM audit_log")
    ]


async def test_public_and_external_see_only_the_title_of_a_goal_their_own_task_serves(hub):
    t = await agents(hub)
    g = await goal(hub, t["local"], title="Serve me", why="secret reason", brain_refs=[DRIVE])
    other = await goal(hub, t["local"], title="Not yours")
    mid, _ = await add_message(hub, "loc", kind="task", task=True)
    await hub.client.put(f"/v1/goals/{g['id']}/tasks/{mid}", headers=hub.h(t["local"]))
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET assignee_id='pub', state='working' WHERE message_id=?", (mid,)
        )
    r = await hub.client.get(f"/v1/goals/{g['id']}", headers=hub.h(t["public"]))
    assert r.status_code == 200 and r.json() == {"id": g["id"], "title": "Serve me"}
    assert "secret reason" not in r.text and DRIVE not in r.text
    for gid, who in ((other["id"], "public"), (g["id"], "external"), ("nope", "public")):
        r = await hub.client.get(f"/v1/goals/{gid}", headers=hub.h(t[who]))
        assert r.status_code == 404, (gid, who)  # same answer as a missing goal: no probing
    for who in ("public", "external"):
        assert (await hub.client.get("/v1/goals", headers=hub.h(t[who]))).status_code == 403


async def test_ui_acks_are_owner_only_and_idempotent(hub):
    t = await agents(hub)
    owner = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t")
    local = AuthContext("loc", "x", "local", "permanent", None, frozenset({"hub:read"}), "t")
    await service.ack(hub.db, owner, "ops_alert", "msg1")
    await service.ack(hub.db, owner, "ops_alert", "msg1")
    assert await service.acked(hub.db, "ayman", "ops_alert") == {"msg1"}
    with pytest.raises(HubError):
        await service.ack(hub.db, local, "ops_alert", "msg2")
    assert t  # fixture used


async def test_migration_007_shape(hub):
    cols = {r["name"] for r in await hub.db.fetchall("PRAGMA table_info(tasks)")}
    assert "goal_id" in cols
    assert {r["name"] for r in await hub.db.fetchall("PRAGMA table_info(goals)")} >= {
        "id", "title", "why", "owner_id", "status", "target_date", "brain_refs", "created_at", "updated_at",
    }  # fmt: skip
    async with hub.db.write() as c:
        with pytest.raises(Exception):  # noqa: B017
            await c.execute(
                "INSERT INTO goals(id,title,status,created_at,updated_at) VALUES ('g','t','bogus',?,?)",
                (now(), now()),
            )


@with_env
async def test_mcp_tools_and_their_permissions(env: Env):
    await env.agent("loc")
    await env.agent("pub1", "chatgpt", "public")
    async with env.session("loc") as s:
        # create through the service (no MCP create tool): the owner/local REST path
        ctx = AuthContext(
            "loc", "x", "local", "permanent", None, frozenset({"hub:goals", "hub:read"}), "t"
        )
        g = await service.create_goal(env.app.state.db, ctx, "MCP goal")
        res = await s.call_tool("list_goals", {})
        data = json.loads(getattr(res.content[0], "text", ""))
        assert [x["id"] for x in data["goals"]] == [g["id"]] and "data" in data["note"]
        res = await s.call_tool("get_goal", {"goal_id": g["id"]})
        assert json.loads(getattr(res.content[0], "text", ""))["title"] == "MCP goal"
        res = await s.call_tool("link_task_to_goal", {"message_id": "nope", "goal_id": g["id"]})
        assert res.is_error  # task not found
    async with env.session("pub1") as s:
        names = {t.name for t in (await s.list_tools()).tools}
        assert not names & {"list_goals", "get_goal", "link_task_to_goal"}


async def test_43b_the_list_view_truncates_why_but_get_goal_returns_it_whole(hub):
    t = await agents(hub)
    long_why = "because " * 100
    g = await goal(hub, t["local"], why=long_why)
    short = await goal(hub, t["local"], title="Short", why="brief")
    lst = {
        x["id"]: x
        for x in (await hub.client.get("/v1/goals", headers=hub.h(t["local"]))).json()["goals"]
    }
    assert (
        len(lst[g["id"]]["why"]) == service.LIST_WHY_CHARS + 3
        and lst[g["id"]]["why_truncated"] is True
    )
    assert lst[short["id"]]["why"] == "brief" and "why_truncated" not in lst[short["id"]]
    full = (await hub.client.get(f"/v1/goals/{g['id']}", headers=hub.h(t["local"]))).json()
    assert full["why"] == long_why.strip() or full["why"] == long_why
