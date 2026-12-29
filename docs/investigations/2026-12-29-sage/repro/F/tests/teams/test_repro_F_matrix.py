# ruff: noqa: F811, T201
"""Investigator F, item 19: every from-state x every target over every path that writes a card, on real app code. Prints the table (-s)."""
from __future__ import annotations

from hub.teams import truth
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.conftest import make_team
from tests.teams.test_pipeline import add

STATES = ("submitted", "working", "input_required", "blocked", "review", "completed", "failed", "canceled")
TO_STATE = ("submitted", "working", "input_required", "review", "completed", "failed", "canceled")
TO_STAGE = ("backlog", "in_progress", "blocked", "review", "complete")
E1 = "kg2-engineer-1"


async def force(hub, k: str, s: str) -> None:
    async with hub.db.write() as c:
        await c.execute("DELETE FROM task_blockers WHERE task_id=?", (k,))
        await c.execute("UPDATE tasks SET state=?, assignee_id=?, blocked_since=NULL WHERE message_id=?",
                        ("input_required" if s == "blocked" else s, E1, k))
        if s == "blocked":
            await c.execute("INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at)"
                            " VALUES (?,?,'owner','ayman','why','x','2026-12-01T00:00:00.000Z')", ("B" + k, k))


async def now_is(hub, k: str) -> str:
    r = await hub.db.fetchone("SELECT state, (SELECT 1 FROM task_blockers b WHERE b.task_id=message_id AND b.resolved_at IS NULL) b FROM tasks WHERE message_id=?", (k,))
    return r["state"] + ("+blk" if r["b"] else "")


async def test_matrix(hub, monkeypatch):
    t = await make_team(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
    monkeypatch.setattr(truth, "ON", True)
    k = (await add(t, assignee=E1))["id"]
    con = await login(hub)

    async def rest_state(to):
        return (await t.call("owner", "PUT", f"/v1/tasks/{k}", json={"state": to})).status_code

    async def rest_stage(to):
        return (await t.call("owner", "PUT", f"/v1/tasks/{k}/stage", json={"stage": to})).status_code

    async def drag(to):
        d = {"stage": to}
        if to == "blocked":
            d |= {"on_kind": "owner", "on_id": "ayman", "reason": "x"}
        return (await con.post(f"/dashboard/work/teams/kg2/tasks/{k}/move", data=d, headers=HX)).status_code

    async def settle(to):
        return await truth.settle(hub.db, None, "ayman", k, to)

    async def block(_):
        return (await t.call("owner", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": "x"})).status_code

    async def claim(_):
        return (await t.call("e1", "POST", f"/v1/tasks/{k}/claim")).status_code

    paths = [("update_task(state)", rest_state, TO_STATE), ("move_task(stage)", rest_stage, TO_STAGE), ("console drag", drag, TO_STAGE),
             ("settle (stale list)", settle, ("close", "park")), ("block", block, ("blocked",)), ("claim", claim, ("working",))]
    from hub.console import teams_data as td
    for name, fn, tos in paths:
        print(f"\n== {name}")
        for s in STATES:
            cells = []
            for to in tos:
                await force(hub, k, s)
                got = await fn(to)
                after = await now_is(hub, k)
                was = "input_required+blk" if s == "blocked" else s
                cells.append(f"{to}: {'OK ' + after if after != was else 'no'} ({got})")
            print(f"  {s:15} " + " | ".join(cells))
    print("\n== what the console TELLS the user is allowed (teams_data.MOVES)")
    for a, b in td.MOVES.items():
        print("  ", a, "->", b)
