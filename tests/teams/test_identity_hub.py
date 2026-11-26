"""TASK-204, hub side: the host's identity report, who is on the hub, the one line per relaunch, the card chip."""

from __future__ import annotations

from tests.teams.conftest import hub, make_team  # noqa: F401

E1, E2 = "kg2-engineer-1", "kg2-engineer-2"


async def report(t, who="owner", **e1):
    members = [
        {"agent_id": E1, "state": "idle", **e1},
        {"agent_id": E2, "state": "idle", "identity": "ok"},
    ]
    return await t.call(
        who, "PUT", "/v1/teams/kg2/member-state", json={"host": "mini", "members": members}
    )


async def lines(hub, room):  # noqa: F811
    rows = await hub.db.fetchall(
        "SELECT sender_id, kind, body FROM messages WHERE room_id=? AND body LIKE '%hub identity%'",
        (room,),
    )
    return [(r["sender_id"], r["kind"], r["body"]) for r in rows]


async def test_identity_report_live_map_card_and_one_line_per_relaunch(hub):  # noqa: F811
    t = await make_team(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
        await c.execute("UPDATE presence SET connected=1 WHERE agent_id=?", (E2,))
    r = await report(t, identity="lost")
    assert r.status_code == 200, r.text
    assert r.json()["live"][E2] is True and r.json()["live"][E1] is False
    team = (await t.call("owner", "GET", "/v1/teams/kg2")).json()
    members = {m["agent_id"]: m for m in team.get("team", team)["members"]}
    assert members[E1]["identity_lost"] is True and members[E2]["identity_lost"] is False
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    assert await lines(hub, room) == [] == await lines(hub, "room-ops")
    for _ in range(2):  # a repeat within 10 minutes says nothing again
        assert (await report(t, identity="ok", identity_relaunched=True)).status_code == 200
    for rid in (room, "room-ops"):
        got = await lines(hub, rid)
        assert len(got) == 1 and got[0][:2] == ("system", "system") and E1 in got[0][2]
    assert (await report(t, identity="mine")).status_code == 422
    assert (await report(t, "lead", identity="lost")).status_code == 403  # only the host/director
    assert (await report(t, "e1", identity="ok")).status_code == 403


async def test_a_paused_hub_says_nothing_about_who_is_live(hub):  # noqa: F811
    t = await make_team(hub)
    from hub.limits import Limits

    async def paused(db):
        return True

    old = Limits.is_paused
    Limits.is_paused = staticmethod(paused)  # type: ignore[assignment]
    try:
        r = await report(t, identity="ok")
    finally:
        Limits.is_paused = old  # type: ignore[method-assign]
    assert r.status_code == 200 and r.json()["live"] == {}
