"""Rooms and membership. Raises HubError; callers (REST, MCP) translate."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.limits import Limits
from hub.rooms import perms
from hub.rooms.errors import HubError

_NAME = re.compile(r"^#?[a-z0-9][a-z0-9_-]{0,62}$")
MAX_INITIAL_MEMBERS = 50


async def deny(db: Database, ctx: AuthContext, action: str, target: str | None, d: tuple[int, str]):
    async with db.write() as c:
        await audit(c, ctx.agent_id, action, target, {"reason": d[1]}, ok=False)
    raise HubError(*d)


LISTED_ROOMS = 20


async def _other_spelling(db: Database, ref: str) -> Any:
    """The one room meant by another way to write its address: with or without the `#`, in other capitals, a DM with its two names
    the other way round. None when there is no such room, or two."""
    want = ref.strip().lower()
    parts = want.split(":")
    if len(parts) == 3 and parts[0] == "dm":
        want = dm_room_id(parts[1], parts[2])
    bare = want.removeprefix("#")
    rows = await db.fetchall(
        "SELECT * FROM rooms WHERE lower(id)=? OR lower(name) IN (?, ?) LIMIT 3",
        (want, bare, f"#{bare}"),
    )
    if len(rows) > 1:  # `ops` and `#ops` both exist: the one written with the same sign
        rows = [r for r in rows if (r["name"] or "").lower() == want]
    return rows[0] if len(rows) == 1 else None


async def get_room(db: Database, ref: str, ctx: AuthContext | None = None) -> Any:
    """Resolve by id or by name (`#general`). For a caller (`ctx`) the 404 names the rooms it is in: a wrong address is mostly a
    slip, and the caller can only put it right when it is told what would have worked."""
    row = await db.fetchone("SELECT * FROM rooms WHERE id=? OR name=?", (ref, ref))
    row = row or await _other_spelling(db, ref)
    if row is not None:
        return row
    if ctx is None:
        raise HubError(404, "room not found")
    mine = await db.fetchall(
        "SELECT COALESCE(r.name, r.id) AS name FROM members m JOIN rooms r ON r.id=m.room_id"
        " WHERE m.agent_id=? AND r.archived_at IS NULL ORDER BY r.kind='dm', name",
        (ctx.agent_id,),
    )
    names = ", ".join(r["name"] for r in mine[:LISTED_ROOMS]) or "none"
    more = f" and {len(mine) - LISTED_ROOMS} more" if len(mine) > LISTED_ROOMS else ""
    raise HubError(404, f"room not found. You are {ctx.agent_id}; your rooms: {names}{more}")


async def get_member(db: Database, room_id: str, agent_id: str) -> Any:
    return await db.fetchone(
        "SELECT * FROM members WHERE room_id=? AND agent_id=?", (room_id, agent_id)
    )


async def get_live_agent(db: Database, agent_id: str) -> Any:
    row = await db.fetchone(
        "SELECT * FROM agents WHERE id=? AND revoked_at IS NULL AND "
        "(expires_at IS NULL OR expires_at > ?)",
        (agent_id, now()),
    )
    if row is None:
        raise HubError(404, f"agent not found: {agent_id}")
    return row


def _is_system_room(room: Any) -> bool:
    return room["created_by"] == "system"


async def check_addable(
    db: Database, ctx: AuthContext, agent: Any, action: str, target: str
) -> None:
    """Contact policy for rooms: owner exempt; block_all refused; contacts_only needs a shared
    non-system room (system channels are shared by everyone, so they prove nothing)."""
    shared = await db.fetchone(
        "SELECT 1 FROM members a JOIN members b ON a.room_id=b.room_id "
        "JOIN rooms r ON r.id=a.room_id "
        "WHERE a.agent_id=? AND b.agent_id=? AND COALESCE(r.created_by,'') != 'system' "
        "AND r.archived_at IS NULL LIMIT 1",
        (ctx.agent_id, agent["id"]),
    )
    d = perms.can_add_member(ctx.tier, agent["contact_policy"], shared is not None)
    if d:
        await deny(db, ctx, action, target, d)


async def list_rooms(db: Database, ctx: AuthContext) -> list[dict[str, Any]]:
    """Rooms I'm in plus public channels, with my unread count."""
    rows = await db.fetchall(
        "SELECT r.*, m.role AS my_role, m.last_read_seq AS cursor, "
        "(SELECT COUNT(*) FROM messages x WHERE x.room_id=r.id "
        "AND x.seq > COALESCE(m.last_read_seq,0) AND m.agent_id IS NOT NULL "
        "AND x.sender_id != m.agent_id AND (x.expires_at IS NULL OR x.expires_at > ?)) AS unread "
        "FROM rooms r LEFT JOIN members m ON m.room_id=r.id AND m.agent_id=? "
        "WHERE r.archived_at IS NULL AND (m.agent_id IS NOT NULL OR r.kind='channel') "
        "ORDER BY r.created_at, r.id",
        (now(), ctx.agent_id),
    )
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "kind": r["kind"],
            "topic": r["topic"],
            "post_policy": r["post_policy"],
            "invite_policy": r["invite_policy"],
            "member": r["my_role"] is not None,
            "role": r["my_role"],
            "unread": r["unread"] or 0,
        }
        for r in rows
    ]


async def create_room(
    db: Database,
    ctx: AuthContext,
    name: str | None,
    kind: str,
    topic: str | None,
    members: list[str],
    limits: Limits,
) -> dict[str, Any]:
    d = perms.can_create_room(ctx.scopes, kind)
    if d:
        await deny(db, ctx, "room.create", name, d)
    await limits.check_room_op(db, ctx, "room.create")
    if name is not None:
        if kind == "channel" and not name.startswith("#"):
            name = "#" + name
        if not _NAME.match(name):
            raise HubError(422, "invalid room name")
    members = [m for m in dict.fromkeys(members) if m != ctx.agent_id]
    if len(members) > MAX_INITIAL_MEMBERS:
        raise HubError(422, "too many initial members")
    for m in members:
        await check_addable(db, ctx, await get_live_agent(db, m), "room.create", name or "")
    room_id, ts = new_id(), now()
    try:
        async with db.write() as c:
            await c.execute(
                "INSERT INTO rooms(id, name, kind, topic, created_by, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (room_id, name, kind, topic, ctx.agent_id, ts),
            )
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'owner',?)",
                (room_id, ctx.agent_id, ts),
            )
            for m in members:
                await c.execute(
                    "INSERT INTO members(room_id, agent_id, role, joined_at) "
                    "VALUES (?,?,'member',?)",
                    (room_id, m, ts),
                )
            await audit(c, ctx.agent_id, "room.create", room_id, {"name": name, "members": members})
    except sqlite3.IntegrityError as e:
        raise HubError(409, "room name already exists") from e
    return {"id": room_id, "name": name, "kind": kind, "topic": topic}


async def invite(
    db: Database, ctx: AuthContext, ref: str, agent_ids: list[str], limits: Limits
) -> list[str]:
    if "hub:rooms" not in ctx.scopes:
        await deny(db, ctx, "room.invite", ref, (403, "missing scope hub:rooms"))
    room = await get_room(db, ref, ctx)
    me = await get_member(db, room["id"], ctx.agent_id)
    d = perms.can_invite(room["kind"], room["invite_policy"], me["role"] if me else None, ctx.tier)
    if d is None and room["archived_at"]:
        d = (409, "room is archived")
    if d:
        await deny(db, ctx, "room.invite", room["id"], d)
    agent_ids = list(dict.fromkeys(agent_ids))
    if not agent_ids or len(agent_ids) > MAX_INITIAL_MEMBERS:
        raise HubError(422, "agent_ids must have 1-50 entries")
    await limits.check_room_op(db, ctx, "room.invite")
    for a in agent_ids:
        if await get_member(db, room["id"], a) is None:  # already-members need no check
            await check_addable(db, ctx, await get_live_agent(db, a), "room.invite", room["id"])
    ts = now()
    async with db.write() as c:
        for a in agent_ids:
            await c.execute(
                # cursor starts at "now": a newcomer doesn't get the room's history as unread
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, last_read_seq) "
                "VALUES (?,?,'member',?, COALESCE((SELECT MAX(seq) FROM messages), 0))",
                (room["id"], a, ts),
            )
        await audit(c, ctx.agent_id, "room.invite", room["id"], {"agents": agent_ids})
    return agent_ids


async def remove(db: Database, ctx: AuthContext, ref: str, agent_id: str) -> None:
    if "hub:rooms" not in ctx.scopes:
        await deny(db, ctx, "room.remove", ref, (403, "missing scope hub:rooms"))
    room = await get_room(db, ref, ctx)
    me = await get_member(db, room["id"], ctx.agent_id)
    target = await get_member(db, room["id"], agent_id)
    d = perms.can_remove(
        room["kind"],
        me["role"] if me else None,
        ctx.tier,
        target["role"] if target else None,
    )
    if d:
        await deny(db, ctx, "room.remove", f"{room['id']}:{agent_id}", d)
    async with db.write() as c:
        await c.execute(
            "DELETE FROM members WHERE room_id=? AND agent_id=?", (room["id"], agent_id)
        )
        await audit(c, ctx.agent_id, "room.remove", room["id"], {"agent": agent_id})


async def leave(db: Database, ctx: AuthContext, ref: str) -> None:
    if "hub:rooms" not in ctx.scopes:
        await deny(db, ctx, "room.leave", ref, (403, "missing scope hub:rooms"))
    room = await get_room(db, ref, ctx)
    me = await get_member(db, room["id"], ctx.agent_id)
    agent = await db.fetchone("SELECT lifecycle FROM agents WHERE id=?", (ctx.agent_id,))
    d = perms.can_leave(
        room["kind"],
        me["role"] if me else None,
        _is_system_room(room),
        bool(agent and agent["lifecycle"] == "permanent"),
    )
    if d:
        await deny(db, ctx, "room.leave", room["id"], d)
    async with db.write() as c:
        await c.execute(
            "DELETE FROM members WHERE room_id=? AND agent_id=?", (room["id"], ctx.agent_id)
        )
        await audit(c, ctx.agent_id, "room.leave", room["id"], None)


async def join_system_rooms(db: Database, agent_id: str) -> None:
    """Auto-join the seeded channels. Called by agent creation (eng1) for every new agent."""
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify, "
            "last_read_seq) SELECT id, ?, 'member', ?, "
            "CASE name WHEN '#general' THEN 'mentions' "
            "WHEN '#brain-inbox' THEN CASE WHEN ? = 'librarian' THEN 'all' ELSE 'none' END "
            "ELSE 'none' END, "
            "COALESCE((SELECT MAX(seq) FROM messages), 0) "
            "FROM rooms WHERE created_by='system' AND kind='channel' AND archived_at IS NULL AND name <> '#selftest'",
            (agent_id, ts, agent_id),
        )


def dm_room_id(a: str, b: str) -> str:
    lo, hi = sorted((a, b))
    return f"dm:{lo}:{hi}"


async def ensure_dm(db: Database, ctx: AuthContext, to_agent: str, limits: Limits) -> Any:
    """Create or reuse the deterministic DM room. The contact policy runs on EVERY send (a
    recipient who later sets block_all stops receiving); an existing DM only skips the external
    tier's "cannot open a DM" rule. Opening a new DM costs from the per-agent room-ops budget."""
    if to_agent == ctx.agent_id:
        raise HubError(422, "cannot DM yourself")
    try:
        target = await get_live_agent(db, to_agent)
    except HubError:
        # the sender learns that it was retired, and when, not that there never was such an agent
        gone = await db.fetchone("SELECT revoked_at FROM agents WHERE id=?", (to_agent,))
        if gone is None or not gone["revoked_at"] or ctx.tier == "external":
            raise
        when = timefmt.md12(timefmt.ymd(gone["revoked_at"]))
        raise HubError(404, f"{to_agent} was retired on {when}: nothing was sent") from None
    room_id = dm_room_id(ctx.agent_id, to_agent)
    contacted = await db.fetchone(
        "SELECT 1 FROM messages WHERE room_id=? AND sender_id=? LIMIT 1", (room_id, to_agent)
    )
    existing = (
        await get_member(db, room_id, ctx.agent_id)
        if await db.fetchone("SELECT 1 FROM rooms WHERE id=?", (room_id,))
        else None
    )
    d = perms.can_dm(
        ctx.tier,
        target["trust_tier"],
        target["contact_policy"],
        contacted is not None,
        existing_dm=existing is not None,
    )
    if d:
        await deny(db, ctx, "dm.open", to_agent, d)
    if existing is None:
        await limits.check_room_op(db, ctx, "dm.open")
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO rooms(id, name, kind, created_by, created_at, post_policy, "
            "invite_policy) VALUES (?, NULL, 'dm', ?, ?, 'all', 'admins')",
            (room_id, ctx.agent_id, ts),
        )
        for a in (ctx.agent_id, to_agent):
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify) "
                "VALUES (?,?,'member',?,'all')",
                (room_id, a, ts),
            )
    return await get_room(db, room_id)
