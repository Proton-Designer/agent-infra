"""Send and read messages. Sender identity always comes from the AuthContext (the token)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext  # pyright: ignore[reportMissingImports]
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.limits import Limits
from hub.limits.manager import HOP_LIMIT
from hub.messages.envelope import ENVELOPE_SELECT, to_envelope
from hub.rooms import perms
from hub.rooms import service as rooms
from hub.rooms.errors import HubError

MAX_BODY_BYTES = 16 * 1024
MAX_DATA_BYTES = 64 * 1024
MAX_MENTIONS = 20
API_KINDS = ("text", "status", "handoff")  # task kinds arrive via the task tools, system via hub
HUMAN_KINDS = ("human",)


def _is_agent(kind: str) -> bool:
    return kind not in HUMAN_KINDS


async def _compute_hop(conn: Any, root: str | None, sender_id: str, sender_kind: str) -> int:
    """Reply depth in agent-only chains: previous message's hop + 1 when an agent replies to a
    different agent; a human message resets it; consecutive posts by one agent don't increment."""
    if root is None or not _is_agent(sender_kind):
        return 0
    async with conn.execute(
        "SELECT m.sender_id, m.hop, a.kind FROM messages m JOIN agents a ON a.id=m.sender_id "
        "WHERE m.id=? OR m.thread_root=? ORDER BY m.seq DESC LIMIT 1",
        (root, root),
    ) as cur:
        last = await cur.fetchone()
    if last is None or not _is_agent(last["kind"]):
        return 0
    if last["sender_id"] != sender_id:
        return last["hop"] + 1
    # Same agent posting again doesn't deepen the chain, but once the chain sits at the limit
    # it must not slip past the breaker by monologuing: only a human reply reopens the thread.
    return last["hop"] if last["hop"] < HOP_LIMIT - 1 else HOP_LIMIT


async def send_message(
    db: Database,
    ctx: AuthContext,
    room_ref: str,
    body: str,
    *,
    data: dict[str, Any] | None = None,
    kind: str = "text",
    thread_root: str | None = None,
    mentions: list[str] | None = None,
    requires_ack: bool = False,
    limits: Limits,  # required: no silent unlimited path
) -> dict[str, Any]:
    if "hub:send" not in ctx.scopes:
        await rooms.deny(db, ctx, "message.send", room_ref, (403, "missing scope hub:send"))
    room = await rooms.get_room(db, room_ref)
    me = await rooms.get_member(db, room["id"], ctx.agent_id)
    d = perms.can_post(room["kind"], room["post_policy"], me["role"] if me else None, ctx.tier)
    if d is None and room["archived_at"]:
        d = (409, "room is archived")
    if d:
        await rooms.deny(db, ctx, "message.send", room["id"], d)
    await limits.guard_paused(db, ctx)
    if not body.strip():
        raise HubError(422, "body must not be empty")
    if len(body.encode()) > MAX_BODY_BYTES:
        raise HubError(413, "body exceeds 16 KB")
    data_json = json.dumps(data, separators=(",", ":")) if data is not None else None
    if data_json is not None and len(data_json.encode()) > MAX_DATA_BYTES:
        raise HubError(413, "data exceeds 64 KB")
    mentions = list(dict.fromkeys(mentions or []))
    if len(mentions) > MAX_MENTIONS:
        raise HubError(422, "too many mentions")
    agent = await db.fetchone("SELECT kind FROM agents WHERE id=?", (ctx.agent_id,))
    sender_kind = agent["kind"] if agent else ctx.kind

    await limits.check_send(db, ctx.agent_id, room["id"])
    msg_id, ts = new_id(), now()
    expires = (
        (datetime.now(UTC) + timedelta(days=room["retention_days"]))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    try:
        return await _insert(
            db, ctx, room, msg_id, ts, expires, sender_kind, body, data_json, kind,
            thread_root, mentions, requires_ack,
        )  # fmt: skip
    except _HopLimit as e:
        await _hop_alert(db, ctx, room, e.root)
        raise HubError(
            409,
            {
                "code": "hop_limit",
                "message": f"thread reached hop {HOP_LIMIT}; further agent replies are blocked",
            },
        ) from None


class _HopLimit(Exception):
    def __init__(self, root: str) -> None:
        self.root = root


async def _hop_alert(db: Database, ctx: AuthContext, room: Any, root: str) -> None:
    """Post to #ops exactly once per thread, and audit every refused reply."""
    async with db.write() as c:
        async with c.execute(
            "SELECT 1 FROM messages WHERE room_id='room-ops' AND kind='system' "
            "AND json_extract(data, '$.thread_root') = ?",
            (root,),
        ) as cur:
            already = await cur.fetchone() is not None
        if not already:
            data = json.dumps({"alert": "hop_limit", "thread_root": root, "room_id": room["id"]})
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at) "
                "VALUES (?, 'room-ops', 'system', 'system', ?, ?, ?)",
                (
                    new_id(),
                    f"Loop breaker: thread {root} in {room['name'] or room['id']} reached hop "
                    f"{HOP_LIMIT}; agent replies in it are blocked until a human replies.",
                    data,
                    now(),
                ),
            )
        await audit(c, ctx.agent_id, "limit.hop", room["id"], {"thread_root": root}, ok=False)


async def _insert(
    db: Database,
    ctx: AuthContext,
    room: Any,
    msg_id: str,
    ts: str,
    expires: str,
    sender_kind: str,
    body: str,
    data_json: str | None,
    kind: str,
    thread_root: str | None,
    mentions: list[str],
    requires_ack: bool,
) -> dict[str, Any]:
    async with db.write() as c:
        root = None
        if thread_root is not None:
            async with c.execute(
                "SELECT id, room_id, thread_root FROM messages WHERE id=?", (thread_root,)
            ) as cur:
                parent = await cur.fetchone()
            if parent is None or parent["room_id"] != room["id"]:
                raise HubError(422, "thread_root not found in this room")
            root = parent["thread_root"] or parent["id"]  # flatten replies-to-replies
        hop = await _compute_hop(c, root, ctx.agent_id, sender_kind)
        if root is not None and hop >= HOP_LIMIT:
            raise _HopLimit(root)
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, data, thread_root, mentions, "
            "requires_ack, hop, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                msg_id,
                room["id"],
                ctx.agent_id,  # stamped from the token, never from the request body
                kind,
                body,
                data_json,
                root,
                json.dumps(mentions) if mentions else None,
                int(requires_ack),
                hop,
                ts,
                expires,
            ),
        )
        seq = cur.lastrowid
        await audit(c, ctx.agent_id, "message.send", room["id"], {"id": msg_id, "seq": seq})
    return {"id": msg_id, "seq": seq, "hop": hop, "room_id": room["id"], "created_at": ts}


async def send_dm(
    db: Database, ctx: AuthContext, to_agent: str, body: str, **kw: Any
) -> dict[str, Any]:
    await kw["limits"].guard_paused(db, ctx)  # before a DM room is created
    room = await rooms.ensure_dm(db, ctx, to_agent)
    return await send_message(db, ctx, room["id"], body, **kw)


async def notify_committed(app_state: Any, db: Database, sent: dict[str, Any], sender: str) -> None:
    """After the write transaction has committed: tell the delivery layer (long-polls, streams,
    wake dispatcher) who has something new. Guarded until TASK-005's notifier is wired."""
    notifier = getattr(app_state, "notifier", None)
    if notifier is None:
        return
    rows = await db.fetchall(
        "SELECT agent_id FROM members WHERE room_id=? AND agent_id != ?",
        (sent["room_id"], sender),
    )
    await notifier.publish(sent["room_id"], sent["seq"], [r["agent_id"] for r in rows])


def _fts_phrase(q: str) -> str:
    """Quote user text as one FTS5 phrase so operators/columns in it are inert."""
    return '"' + q.replace('"', '""') + '"'


async def history(
    db: Database,
    ctx: AuthContext,
    room_ref: str,
    before: int | None = None,
    limit: int = 50,
    q: str | None = None,
) -> dict[str, Any]:
    if "hub:read" not in ctx.scopes:
        await rooms.deny(db, ctx, "message.history", room_ref, (403, "missing scope hub:read"))
    room = await rooms.get_room(db, room_ref)
    me = await rooms.get_member(db, room["id"], ctx.agent_id)
    if me is None and ctx.tier != "owner":
        await rooms.deny(db, ctx, "message.history", room["id"], (403, "not a member"))
    limit = max(1, min(limit, 100))
    sql = (
        ENVELOPE_SELECT + " WHERE m.room_id=:room AND (m.expires_at IS NULL OR m.expires_at > :now)"
    )
    params: dict[str, Any] = {"room": room["id"], "now": now(), "limit": limit}
    if before is not None:
        sql += " AND m.seq < :before"
        params["before"] = before
    if q:
        sql += " AND m.seq IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH :q)"
        params["q"] = _fts_phrase(q)
    sql += " ORDER BY m.seq DESC LIMIT :limit"
    rows = await db.fetchall(sql, params)
    msgs = [to_envelope(r) for r in reversed(rows)]
    return {
        "messages": msgs,
        "next_before": msgs[0]["seq"] if len(msgs) == limit else None,
    }
