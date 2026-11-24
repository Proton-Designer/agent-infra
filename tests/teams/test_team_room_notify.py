"""TASK-172: team members hear EVERY message in their team room (notify='all'), not only @mentions.

Prod case: the owner posted in a team room without an @mention and nobody got it, because members joined with the default
notify='mentions'. Fixes: room sync joins/raises members to 'all' (a deliberate 'none' stays), migration 019 repairs existing team
rooms, and the push/inbox filter lets every message through in a notify='all' room (plain: no sender filtering), while shared channels
stay on 'mentions'."""

from __future__ import annotations

from pathlib import Path

from hub.delivery.inbox import fetch_inbox
from tests.teams.conftest import make_team

MIG = Path(__file__).resolve().parents[2] / "hub" / "db" / "migrations" / "019_team_room_notify.sql"
MEMBERS = ("kg2-lead-1", "kg2-engineer-1", "kg2-engineer-2")


async def notify_of(hub, room_id):
    rows = await hub.db.fetchall("SELECT agent_id, notify FROM members WHERE room_id=?", (room_id,))
    return {r["agent_id"]: r["notify"] for r in rows}


async def room_of(hub):
    return (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]


async def test_room_sync_joins_team_members_with_notify_all_and_raises_old_rows(hub):
    t = await make_team(hub)
    room = await room_of(hub)
    got = await notify_of(hub, room)
    assert all(got[m] == "all" for m in MEMBERS), got  # joined by the sync in make_team
    # an existing 'mentions' row (a team created before the fix) is raised; a deliberate 'none' is kept; sync is idempotent
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET notify='mentions' WHERE room_id=? AND agent_id='kg2-engineer-1'",
            (room,),
        )
        await c.execute(
            "UPDATE members SET notify='none' WHERE room_id=? AND agent_id='kg2-engineer-2'",
            (room,),
        )
    for _ in range(2):
        r = await t.call("owner", "POST", "/v1/teams/kg2/room/sync")
        assert r.status_code == 200, r.text
    got = await notify_of(hub, room)
    assert (
        got["kg2-engineer-1"] == "all"
        and got["kg2-engineer-2"] == "none"
        and got["kg2-lead-1"] == "all"
    )


async def test_migration_019_repairs_existing_team_rooms_and_nothing_else(hub):
    await make_team(hub)
    room = await room_of(hub)
    other = await hub.make("bystander")  # noqa: F841
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET notify='mentions' WHERE room_id=? AND agent_id!='ayman'", (room,)
        )
        await c.execute(
            "UPDATE members SET notify='none' WHERE room_id=? AND agent_id='kg2-engineer-2'",
            (room,),
        )
        # a non-team room with a mentions member must be untouched
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify) VALUES ('room-general','kg2-lead-1','member','2026-01-01T00:00:00.000Z','mentions')"
        )
        await c.execute(
            "UPDATE members SET notify='mentions' WHERE room_id='room-general' AND agent_id='kg2-lead-1'"
        )
        # a removed team member is not raised
        await c.execute(
            "UPDATE team_members SET removed_at='2026-01-02T00:00:00.000Z' WHERE team_id='kg2' AND agent_id='kg2-engineer-1'"
        )
    sql = MIG.read_text()
    for _ in range(2):  # idempotent
        async with hub.db.write() as c:
            await c.executescript(sql)
    got = await notify_of(hub, room)
    assert got["kg2-lead-1"] == "all"
    assert got["kg2-engineer-2"] == "none"  # a deliberate 'none' stays
    assert got["kg2-engineer-1"] == "mentions"  # removed from the team: not touched
    other_room = await notify_of(hub, "room-general")
    assert other_room.get("kg2-lead-1") == "mentions"  # a non-team room is not touched


async def test_every_message_in_a_notify_all_room_is_pushed_without_an_at_mention(hub):
    from tests.delivery.conftest import add_message

    t = await make_team(hub)
    room = await room_of(hub)
    # ayman (the owner) posts in the team room, no @mention anywhere
    r = await t.call(
        "owner", "POST", f"/v1/rooms/{room}/messages", json={"body": "everyone: react to this"}
    )
    assert r.status_code in (200, 201), r.text
    r = await t.call("e1", "POST", f"/v1/rooms/{room}/messages", json={"body": "engineer chatter"})
    assert r.status_code in (200, 201), r.text

    async def pushed(who):  # exactly what hub_channel's push asks for (mentions_only=True)
        return [
            m["content"]
            for m in await fetch_inbox(
                hub.db, who, since=0, room=None, mentions_only=True, limit=50
            )
        ]

    lead = await pushed("kg2-lead-1")
    assert "everyone: react to this" in lead  # the owner's message reaches the lead (the prod bug)
    assert (
        "engineer chatter" in lead
    )  # plain policy: no sender filtering, everything in the team room is heard
    assert "everyone: react to this" in await pushed("kg2-engineer-2")
    # a member who is only on 'mentions' (or 'none') still does NOT get it pushed
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET notify='mentions' WHERE room_id=? AND agent_id='kg2-engineer-2'",
            (room,),
        )
    assert "everyone: react to this" not in await pushed("kg2-engineer-2")
    # the full inbox (read_inbox / the wake's doorbell) shows everything regardless
    full = [
        m["content"]
        for m in await fetch_inbox(
            hub.db, "kg2-lead-1", since=0, room=None, mentions_only=False, limit=50
        )
    ]
    assert "engineer chatter" in full
    assert add_message  # (helper import kept for symmetry with the delivery tests)


async def test_shared_channels_stay_on_mentions_only(hub):
    await make_team(hub)
    r = await hub.client.post(
        "/v1/rooms/room-general/messages", json={"body": "hello channel"}, headers=hub.h(hub.admin)
    )
    assert r.status_code in (200, 201), r.text
    rows = await hub.db.fetchall(
        "SELECT notify FROM members WHERE room_id='room-general' AND agent_id='kg2-lead-1'"
    )
    pushed = [
        m["content"]
        for m in await fetch_inbox(
            hub.db, "kg2-lead-1", since=0, room=None, mentions_only=True, limit=50
        )
    ]
    assert (
        "hello channel" not in pushed
    )  # a team member in #general is on 'mentions': a plain post is not pushed
    assert all(
        r["notify"] != "all" for r in rows
    )  # and joining a team never raised its notify in shared channels
