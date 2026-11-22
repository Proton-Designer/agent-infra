import asyncio

import pytest

from tests.delivery.conftest import add_message


async def _setup(hub, n=2):
    toks = [await hub.make(f"w{i}") for i in range(n)]
    await hub.make("poster")
    mid, _ = await add_message(hub, "poster", kind="task", task=True)
    return toks, mid


async def test_claim_race_exactly_one_winner(hub):
    toks, mid = await _setup(hub, 5)
    rs = await asyncio.gather(
        *[hub.client.post(f"/v1/tasks/{mid}/claim", headers=hub.h(t)) for t in toks]
    )
    codes = sorted(r.status_code for r in rs)
    assert codes == [200, 409, 409, 409, 409]
    winner = next(r for r in rs if r.status_code == 200).json()["assignee_id"]
    row = await hub.db.fetchone("SELECT state, assignee_id FROM tasks WHERE message_id=?", (mid,))
    assert (row["state"], row["assignee_id"]) == ("working", winner)


async def test_claim_unknown_or_not_in_room_is_404(hub):
    (t0, _), mid = await _setup(hub)
    assert (await hub.client.post("/v1/tasks/nope/claim", headers=hub.h(t0))).status_code == 404
    async with hub.db.write() as c:
        await c.execute("DELETE FROM members WHERE agent_id='w0'")
    assert (await hub.client.post(f"/v1/tasks/{mid}/claim", headers=hub.h(t0))).status_code == 404


async def test_state_machine(hub):
    (t0, t1), mid = await _setup(hub)
    h0, h1 = hub.h(t0), hub.h(t1)
    put = lambda h, **b: hub.client.put(f"/v1/tasks/{mid}", headers=h, json=b)  # noqa: E731
    # cannot skip claim
    assert (await put(h0, state="completed")).status_code == 403  # not assignee yet
    await hub.client.post(f"/v1/tasks/{mid}/claim", headers=h0)
    assert (await put(h1, state="completed")).status_code == 403  # someone else
    assert (await put(h0, state="bogus")).status_code == 422
    assert (await put(h0, state="submitted")).status_code == 409
    assert (await put(h0, state="input_required", note="need info")).status_code == 200
    assert (await put(h0, state="working")).status_code == 200
    r = await put(h0, state="completed", result_ref="note:abc")
    assert r.status_code == 200
    row = await hub.db.fetchone("SELECT state, result_ref FROM tasks WHERE message_id=?", (mid,))
    assert (row["state"], row["result_ref"]) == ("completed", "note:abc")
    assert (await put(h0, state="working")).status_code == 409  # terminal
    actions = [r["action"] for r in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "task.claim" in actions and actions.count("task.update") == 3


async def test_poster_can_cancel_unclaimed_but_not_complete(hub):
    await hub.make("w0")
    poster_tok = await hub.make("poster2")
    mid, _ = await add_message(hub, "poster2", kind="task", task=True)
    h = hub.h(poster_tok)
    assert (
        await hub.client.put(f"/v1/tasks/{mid}", headers=h, json={"state": "completed"})
    ).status_code == 403
    assert (
        await hub.client.put(f"/v1/tasks/{mid}", headers=h, json={"state": "canceled"})
    ).status_code == 200
    w = await hub.make("w9")
    assert (await hub.client.post(f"/v1/tasks/{mid}/claim", headers=hub.h(w))).status_code == 409


async def test_tasks_need_scope(hub):
    t = await hub.make("ro", scopes=["hub:read"])
    assert (await hub.client.post("/v1/tasks/x/claim", headers=hub.h(t))).status_code == 403


async def test_task_endpoints_obey_pause_and_send_budget(hub):
    from hub.limits import get_limits

    toks, mid = await _setup(hub, 2)
    limits = get_limits(hub.app.state)
    # global pause: non-owner claim/update refused with 503, nothing changes
    async with hub.db.write() as c:
        await c.execute("UPDATE hub_state SET value='1' WHERE key='paused'")
    r = await hub.client.post(f"/v1/tasks/{mid}/claim", headers=hub.h(toks[0]))
    assert r.status_code == 503 and r.json()["detail"]["code"] == "paused"
    row = await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (mid,))
    assert row["state"] == "submitted"
    async with hub.db.write() as c:
        await c.execute("UPDATE hub_state SET value='0' WHERE key='paused'")
    # send budget: exhausted agent gets 429 before any write
    limits.agent_sends.limit = 1
    limits.agent_sends.hit("w1")
    r = await hub.client.post(f"/v1/tasks/{mid}/claim", headers=hub.h(toks[1]))
    assert r.status_code == 429
    assert (await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (mid,)))[
        "state"
    ] == "submitted"
    limits.agent_sends.limit = 30
    assert (
        await hub.client.post(f"/v1/tasks/{mid}/claim", headers=hub.h(toks[1]))
    ).status_code == 200


async def test_task_service_functions_are_what_routes_call(hub):
    """eng2's MCP tools call these directly: same guards, same atomic claim, same events."""
    from hub.auth.deps import AuthContext
    from hub.delivery.tasks import claim_task, update_task
    from hub.limits import get_limits

    await hub.make("w0")
    await hub.make("poster")
    mid, _ = await add_message(hub, "poster", kind="task", task=True)
    ctx = AuthContext("w0", "sdk_worker", "local", "permanent", None, frozenset({"hub:tasks"}), "t")
    limits, notifier = get_limits(hub.app.state), hub.app.state.notifier
    sub = notifier.subscribe("poster")
    r = await claim_task(hub.db, ctx, mid, limits, notifier)
    assert r == {"message_id": mid, "state": "working", "assignee_id": "w0"}
    kinds = [sub.queue.get_nowait()[0] for _ in range(sub.queue.qsize())]
    assert kinds == ["message", "task_update"]
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as e:
        await claim_task(hub.db, ctx, mid, limits, notifier)
    assert e.value.status_code == 409
    done = await update_task(hub.db, ctx, mid, "completed", "ok", "note:1", limits, notifier)
    assert done["state"] == "completed"
    with pytest.raises(HTTPException) as e:
        await update_task(hub.db, ctx, mid, "bogus", None, None, limits, notifier)
    assert e.value.status_code == 422


async def test_claimed_by_me_lists_only_my_working_and_input_required_tasks(hub):
    (t0, t1), m1 = await _setup(hub)
    m2, _ = await add_message(hub, "poster", kind="task", task=True)
    m3, _ = await add_message(hub, "poster", kind="task", task=True)
    m4, _ = await add_message(hub, "poster", kind="task", task=True)
    h0, h1 = hub.h(t0), hub.h(t1)
    for m in (m1, m2, m3):
        assert (await hub.client.post(f"/v1/tasks/{m}/claim", headers=h0)).status_code == 200
    await hub.client.post(f"/v1/tasks/{m4}/claim", headers=h1)  # someone else's
    await hub.client.put(f"/v1/tasks/{m2}", headers=h0, json={"state": "input_required"})
    await hub.client.put(f"/v1/tasks/{m3}", headers=h0, json={"state": "completed"})
    r = await hub.client.get("/v1/tasks?claimed_by=me", headers=h0)
    assert r.status_code == 200
    got = {t["message_id"]: t["state"] for t in r.json()["tasks"]}
    assert got == {m1: "working", m2: "input_required"}  # not the completed one, not w1's
    assert set(r.json()["tasks"][0]) == {"message_id", "state", "claimed_at", "updated_at"}
    assert (await hub.client.get("/v1/tasks?claimed_by=w1", headers=h0)).status_code == 422
    assert (await hub.client.get("/v1/tasks", headers=h0)).status_code == 422
    no_scope = await hub.make("noscope", scopes=["hub:read"])
    assert (
        await hub.client.get("/v1/tasks?claimed_by=me", headers=hub.h(no_scope))
    ).status_code == 403
