"""SEND-ONLY-FORWARD: a message to an address nobody reads is copied to whoever reads for it, or said to be unread.
Never silently stored (two DMs to a send-only voice identity sat unread and nobody was told)."""

from __future__ import annotations

import json
from typing import Any

from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery import addressed, notices
from hub.messages import system_posts
from hub.rooms import perms
from hub.rooms.service import dm_room_id

LABEL = "[forwarded: sent to {to}, which does not read the hub]"
NEW_AGENT_S = 24 * 3600  # "never read anything" says nothing about an agent registered today
OPENED = "opened-inbox:"  # hub_state key per agent: it has asked for its messages at least once (`opened`)
# Has this agent ever read? Its read cursor alone does not say so: joining a room sets one, to the newest message there is. Reading is: it
# asked for its messages, its cursor went forward (that writes a read receipt), or, for a reader from before `opened` whose receipts are
# gone, its cursor stands on a message from after it joined (a moment is allowed: the join takes its time before it is stored).
HAS_READ = (
    f"(EXISTS (SELECT 1 FROM hub_state hs WHERE hs.key='{OPENED}' || a.id)"
    " OR EXISTS (SELECT 1 FROM members hm WHERE hm.agent_id=a.id AND hm.last_read_seq > 0 AND ("
    "EXISTS (SELECT 1 FROM receipt_events e WHERE e.room_id=hm.room_id AND e.agent_id=hm.agent_id AND e.kind='read')"
    " OR (SELECT x.created_at FROM messages x WHERE x.seq <= hm.last_read_seq ORDER BY x.seq DESC LIMIT 1)"
    " > strftime('%Y-%m-%dT%H:%M:%fZ', hm.joined_at, '+5 seconds')))) AS has_read"
)
LISTENING_S = 120  # as queue.HEARTBEAT_FRESH_S
REPEAT_S = 24 * 3600  # one "nobody reads this" line per sender and address in this time


async def opened(db: Database, agent_id: str) -> None:
    """This agent asked for its messages, whether or not there were any: somebody reads here. Written once per agent."""
    key = OPENED + agent_id
    if await db.fetchone("SELECT 1 FROM hub_state WHERE key=?", (key,)) is None:
        async with db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO hub_state(key, value, updated_at) VALUES (?,'1',?)",
                (key, now()),
            )


async def has_read(db: Database, agent_id: str) -> bool:
    row = await db.fetchone(f"SELECT {HAS_READ} FROM agents a WHERE a.id=?", (agent_id,))
    return row is not None and bool(row["has_read"])


async def _agent(c: Any, agent_id: str) -> Any:
    async with c.execute(
        "SELECT a.id, a.kind, a.trust_tier, a.contact_policy, a.wake, a.inbox_to, a.send_only, a.scopes, a.created_at,"
        f" {HAS_READ}, p.connected, p.heartbeat_at FROM agents a LEFT JOIN presence p ON p.agent_id=a.id"
        " WHERE a.id=? AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > ?)",
        (agent_id, now()),
    ) as cur:
        return await cur.fetchone()


async def _one(c: Any, sql: str, args: tuple[Any, ...] | dict[str, Any]) -> bool:
    async with c.execute(sql, args) as cur:
        return await cur.fetchone() is not None


def only_sends(a: Any) -> str | None:
    """Why this address has no reader by what it is, or None. `a`: send_only, scopes, wake, created_at and `has_read` of the agent. A
    machine's supervisor signs in and calls the hub all day, which looks like listening, and never reads a message."""
    if a["send_only"]:
        return "it only sends"
    held = json.loads(a["scopes"] or "[]")
    if "hub:provision" in held and "admin" not in held and _never_read(a):
        return "it is a machine's supervisor, a program that reads no messages"
    return None


def _never_read(a: Any) -> bool:
    wake = json.loads(a["wake"]) if a["wake"] else None
    if wake and wake.get("type") != "none":
        return False
    return not a["has_read"] and a["created_at"] <= in_seconds(-NEW_AGENT_S)


def _why_unread(a: Any) -> str | None:
    """Why nobody will read what is sent to `a` (which has no forward target), or None."""
    if why := only_sends(a):
        return why
    if a["kind"] in ("human", "system") or a["connected"]:
        return None
    if (a["heartbeat_at"] or "") > in_seconds(-LISTENING_S) or not _never_read(a):
        return None
    return "it has no wake and has never read the hub"


async def notes(db: Database) -> dict[str, str]:
    """For search results and agent cards: where the messages sent to a send-only address go."""
    out = {}
    for a in await db.fetchall(
        "SELECT a.id, a.kind, a.wake, a.inbox_to, a.send_only, a.scopes, a.created_at, p.connected, p.heartbeat_at,"
        f" {HAS_READ} FROM agents a LEFT JOIN presence p ON p.agent_id=a.id WHERE a.revoked_at IS NULL"
    ):
        if a["inbox_to"]:
            out[a["id"]] = f"send-only: messages go to {a['inbox_to']}"
        elif _why_unread(a):
            out[a["id"]] = "send-only: nobody reads messages sent here"
    return out


async def _may_dm(c: Any, ctx: AuthContext, target: Any) -> bool:
    """The contact policy holds for a forwarded copy too: forwarding opens no door the sender does not have."""
    room = dm_room_id(ctx.agent_id, target["id"])
    contacted = await _one(
        c, "SELECT 1 FROM messages WHERE room_id=? AND sender_id=? LIMIT 1", (room, target["id"])
    )
    existing = await _one(
        c, "SELECT 1 FROM members WHERE room_id=? AND agent_id=?", (room, ctx.agent_id)
    )
    return (
        perms.can_dm(
            ctx.tier,
            target["trust_tier"],
            target["contact_policy"],
            contacted,
            existing_dm=existing,
        )
        is None
    )


async def apply(
    c: Any, ctx: AuthContext, room: Any, seq: int, mentions: list[str]
) -> dict[str, Any]:
    """Inside the send's own write transaction, so a message has its copy or does not exist. Returns the extra result keys:
    `_forwarded` (copies made) and `_unreachable` (a DM nobody will read)."""
    sender = ctx.agent_id
    dm_with = None
    if room["kind"] == "dm":
        async with c.execute(
            "SELECT agent_id FROM members WHERE room_id=? AND agent_id != ?", (room["id"], sender)
        ) as cur:
            other = await cur.fetchone()
        dm_with = other["agent_id"] if other else None
    # a reply in a thread it started or took part in is for it as well (addressed.thread_sql), whoever else it names
    async with c.execute(
        "SELECT a.id FROM agents a JOIN messages m ON m.seq=:seq JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=a.id"
        " WHERE (a.inbox_to IS NOT NULL OR a.send_only) AND a.revoked_at IS NULL"
        f" AND {addressed.thread_sql('a.id')} AND {notices.rings_sql('a.id')}",
        {"seq": seq},
    ) as cur:
        in_thread = [r["id"] for r in await cur.fetchall()]
    addressed_to: list[str] = [
        x for x in dict.fromkeys([dm_with, *mentions, *in_thread]) if x and x != sender
    ]
    copies: list[dict[str, Any]] = []
    out: dict[str, Any] = {}
    for address in addressed_to:
        a = await _agent(c, address)
        if a is None:
            continue
        reason = None
        if to := a["inbox_to"]:
            if to == sender or to in addressed_to or any(x["to"] == to for x in copies):
                continue  # they have it already
            named = address in (dm_with, *mentions)
            if (
                not named
                and await _one(  # its reader takes part in that thread itself: it has it already
                    c,
                    "SELECT 1 FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=:to"
                    f" WHERE m.seq=:seq AND {addressed.thread_sql(':to')}",
                    {"to": to, "seq": seq},
                )
            ):
                continue
            target = await _agent(c, to)
            if target is not None and await _may_dm(c, ctx, target):
                copies.append(await _copy(c, seq, sender, address, to))
                continue
            reason = f"it is read by {to}, which you cannot message"
        elif sender != "system":
            reason = _why_unread(a)
        if reason and address == dm_with:
            out["_unreachable"] = {"agent": address, "reason": reason}
            line = await _say(c, room["id"], address, reason)
            if line is not None:
                out["_unreachable"] |= {"seq": line, "room_id": room["id"]}
    if copies:
        out["_forwarded"] = copies
    return out


async def _copy(c: Any, seq: int, sender: str, address: str, to: str) -> dict[str, Any]:
    """The same words in the DM between the SENDER and the reader: the sender stays the hub-stamped sender, so Ayman's own
    message keeps his authority and an agent's stays untrusted."""
    # here, not at the top: reaper imports the message service, which imports this module
    from hub.delivery.reaper import _ensure_dm

    room = await _ensure_dm(c, sender, to)
    async with c.execute("SELECT * FROM messages WHERE seq=?", (seq,)) as cur:
        m = await cur.fetchone()
    data = json.loads(m["data"]) if m["data"] else {}
    data.pop("task", None)  # a copy is a message to read, never a second task
    data["forwarded"] = {"to": address, "message_id": m["id"]}
    body = f"{LABEL.format(to=address)}\n{m['body']}"
    async with c.execute(
        "SELECT COUNT(*) AS n FROM attachments WHERE message_id=?", (m["id"],)
    ) as cur:
        files = await cur.fetchone()
    if files and files["n"]:
        body += f"\n[{files['n']} attachment(s)]"  # listed on this copy too (attachments.attach)
    cur = await c.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, data, mentions, requires_ack, hop, created_at,"
        " expires_at, chain_id, caused_by) VALUES (?,?,?,?,?,?,NULL,?,?,?,?,?,?)",
        (
            new_id(), room, sender, "text", body, json.dumps(data, separators=(",", ":")),
            m["requires_ack"], m["hop"], m["created_at"], m["expires_at"], m["chain_id"], m["id"],
        ),
    )  # fmt: skip
    return {"for": address, "to": to, "room_id": room, "seq": cur.lastrowid}


async def _say(c: Any, room: str, address: str, reason: str) -> int | None:
    if not await _one(c, "SELECT 1 FROM agents WHERE id='system'", ()):
        return None
    if await _one(
        c,
        "SELECT 1 FROM messages WHERE room_id=? AND sender_id='system' AND created_at > ?"
        " AND json_extract(data,'$.alert')='unreachable' AND json_extract(data,'$.agent')=?",
        (room, in_seconds(-REPEAT_S), address),
    ):
        return None
    return await system_posts._insert(
        c,
        room,
        f"Nobody reads {address}: {reason}. Your message is stored but will not be seen; no other reader is set.",
        {"alert": "unreachable", "agent": address},
        now(),
    )


class ForwardError(Exception):
    pass


async def settings(db: Database, agent_id: str) -> dict[str, Any] | None:
    r = await db.fetchone("SELECT inbox_to, send_only FROM agents WHERE id=?", (agent_id,))
    return {"inbox_to": r["inbox_to"] or "", "send_only": bool(r["send_only"])} if r else None


async def set_inbox(
    db: Database, actor: str, agent_id: str, inbox_to: str | None, send_only: bool
) -> None:
    """Owner only (his console session, or the CLI on his machine). One hop: a reader reads for itself."""
    to = (inbox_to or "").strip() or None
    async with db.write() as c:
        if await _agent(c, agent_id) is None:
            raise ForwardError("no such agent")
        if to is not None:
            target = await _agent(c, to)
            if to == agent_id or target is None:
                raise ForwardError("the reader must be another live agent")
            if target["inbox_to"] or target["send_only"]:
                raise ForwardError(f"{to} does not read its own inbox")
        if (to or send_only) and await _one(
            c, "SELECT 1 FROM agents WHERE inbox_to=? AND revoked_at IS NULL", (agent_id,)
        ):
            raise ForwardError(f"others are read by {agent_id}: it has to read its own inbox")
        await c.execute(
            "UPDATE agents SET inbox_to=?, send_only=? WHERE id=?", (to, int(send_only), agent_id)
        )
        await audit(c, actor, "agent.inbox", agent_id, {"inbox_to": to, "send_only": send_only})
