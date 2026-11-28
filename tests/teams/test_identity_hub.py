"""TASK-204, hub side: the host's identity report, who is on the hub, the one line per relaunch, the card chip."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.auth.tokens import in_seconds
from hub.db.util import now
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
    assert await lines(hub, room) == [] == await lines(hub, "dm:ayman:system")
    for _ in range(2):  # a repeat within 10 minutes says nothing again
        assert (await report(t, identity="ok", identity_relaunched=True)).status_code == 200
    assert await lines(hub, "room-ops") == []  # a team name is not for every agent
    for rid in (room, "dm:ayman:system"):
        got = await lines(hub, rid)
        assert len(got) == 1 and got[0][:2] == ("system", "system") and E1 in got[0][2]
    from hub.console import needs_card

    card = await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC))
    assert card["notices"] == []  # NEEDS-SIGNAL: already repaired, nothing for him to do
    assert (await report(t, identity="mine")).status_code == 422
    assert (await report(t, "lead", identity="lost")).status_code == 403  # only the host/director
    assert (await report(t, "e1", identity="ok")).status_code == 403


async def test_a_paused_hub_says_nothing_about_who_is_live(hub, monkeypatch):  # noqa: F811
    t = await make_team(hub)
    from hub.limits import Limits

    async def paused(db):
        return True

    monkeypatch.setattr(Limits, "is_paused", staticmethod(paused))
    r = await report(t, identity="ok")
    assert r.status_code == 200 and r.json()["live"] == {}


async def live(t) -> bool:
    r = await report(t, identity="ok")
    assert r.status_code == 200, r.text
    return r.json()["live"][E1]


async def sql(hub, statement, *args):  # noqa: F811
    async with hub.db.write() as c:
        await c.execute(statement, args)


async def quiet(hub):  # noqa: F811
    """E1 as an idle member with push off: nothing in presence, no recent use of its token, no beacon."""
    await sql(
        hub,
        "UPDATE presence SET connected=0, heartbeat_at=? WHERE agent_id=?",
        in_seconds(-900),
        E1,
    )
    await sql(hub, "UPDATE tokens SET last_used_at=? WHERE agent_id=?", in_seconds(-900), E1)
    await sql(hub, "DELETE FROM agent_beacons WHERE agent_id=?", E1)


async def test_a_member_using_its_own_token_is_on_the_hub_without_any_presence(hub):  # noqa: F811
    """The false "identity lost": idle members with push off were relaunched every hour while using their tokens."""
    t = await make_team(hub)
    await sql(hub, "UPDATE teams SET status='running' WHERE id='kg2'")
    await quiet(hub)
    assert await live(t) is False  # truly absent: still found out
    assert (
        await t.call("e1", "GET", "/v1/inbox/peek")
    ).status_code == 200  # a real use of its token
    await sql(
        hub,
        "UPDATE presence SET connected=0, heartbeat_at=? WHERE agent_id=?",
        in_seconds(-900),
        E1,
    )
    assert await live(t) is True


@pytest.mark.parametrize(
    "spoil",
    ["revoked_at", "expires_at", "stale"],
)
async def test_a_dead_or_old_token_use_does_not_count(hub, spoil):  # noqa: F811
    t = await make_team(hub)
    await quiet(hub)
    await sql(hub, "UPDATE tokens SET last_used_at=? WHERE agent_id=?", now(), E1)
    assert await live(t) is True
    if spoil == "stale":
        await sql(hub, "UPDATE tokens SET last_used_at=? WHERE agent_id=?", in_seconds(-121), E1)
    else:
        await sql(hub, f"UPDATE tokens SET {spoil}=? WHERE agent_id=?", in_seconds(-1), E1)  # noqa: S608
    assert await live(t) is False


@pytest.mark.parametrize(
    "state,age,want",
    [("idle", 5, True), ("working", 5, True), ("stopped", 5, False), ("idle", 300, False)],
)
async def test_a_fresh_beacon_counts_unless_the_session_said_it_stopped(hub, state, age, want):  # noqa: F811
    t = await make_team(hub)
    await quiet(hub)
    at = in_seconds(-age)
    await sql(
        hub,
        "INSERT INTO agent_beacons(agent_id, state, at, since) VALUES (?,?,?,?)",
        E1,
        state,
        at,
        at,
    )
    assert await live(t) is want
