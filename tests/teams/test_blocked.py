# ruff: noqa: F811
"""TASK-214, hub side: blocked = in a long command AND messages arrived; one line per episode; the chip."""

from __future__ import annotations

from tests.teams.conftest import hub, make_team  # noqa: F401

E1 = "kg2-engineer-1"


async def report(t, blocked_s):
    r = await t.call("owner", "PUT", "/v1/teams/kg2/member-state",
                     json={"host": "mini", "members": [{"agent_id": E1, "state": "busy", "blocked_s": blocked_s}]})  # fmt: skip
    assert r.status_code == 200, r.text


async def member(t):
    team = (await t.call("owner", "GET", "/v1/teams/kg2")).json()
    return next(m for m in team.get("team", team)["members"] if m["agent_id"] == E1)


async def lines(hub):
    rows = await hub.db.fetchall(
        "SELECT body FROM messages WHERE kind='system' AND body LIKE '%blocked in a long command%'"
    )
    return [r["body"] for r in rows]


async def test_blocked_needs_a_long_command_and_waiting_messages_and_is_said_once(hub):
    t = await make_team(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
    await report(t, 600)
    assert (await member(t))["blocked_waiting"] is None and await lines(
        hub
    ) == []  # nothing is waiting for it
    for i in range(2):
        r = await t.call(
            "lead", "POST", f"/v1/dm/{E1}/messages", json={"body": f"are you there {i}"}
        )
        assert r.status_code == 201, r.text
    await report(t, 600)
    await report(t, 630)
    assert (await member(t))["blocked_waiting"] == 2
    assert await lines(hub) == [f"{E1} is blocked in a long command; 2 messages waiting."]
    await report(t, 0)
    assert (await member(t))["blocked_waiting"] is None
    await report(t, 600)
    assert len(await lines(hub)) == 2  # a new episode is said again
    bad = await t.call("owner", "PUT", "/v1/teams/kg2/member-state", json={"host": "mini", "members": [{"agent_id": E1, "state": "busy", "blocked_s": -1}]})  # fmt: skip
    assert bad.status_code == 422
