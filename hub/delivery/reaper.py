"""Reaper (docs/20 §4): expire agents, kill children with their parent, tidy up after them.

Runs every 60 s. For each dead agent: revoke it and its tokens, release the tasks it holds,
forward its unread DMs to its parent (or `ayman`), remove it from rooms with a `system`
message, mark it offline. Messages it sent stay.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite

from hub import alive, clockguard
from hub.auth.audit import audit
from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery import tasks as dtasks
from hub.delivery.notify import Notifier
from hub.delivery.presence import PRESENCE_TIERS, Presence, offline_event

log = logging.getLogger("hub.reaper")

SESSION_IDLE_REAP_S = 15 * 60  # session agents: gone this long after the last heartbeat
MAX_FORWARDED_DMS = 50
PROTECTED = ("ayman", "system")

_DEAD_SQL = """
WITH RECURSIVE dead(id) AS (
  SELECT id FROM agents WHERE expires_at <= :now OR revoked_at IS NOT NULL
  UNION
  SELECT id FROM agents a WHERE a.lifecycle = 'session' AND a.revoked_at IS NULL
    AND EXISTS (SELECT 1 FROM presence p WHERE p.agent_id = a.id AND p.connected = 0
                AND COALESCE(p.heartbeat_at, a.created_at) <= :idle_cut)
  UNION
  SELECT a.id FROM agents a JOIN dead d ON a.parent_id = d.id
)
SELECT a.id, a.parent_id FROM agents a JOIN dead ON dead.id = a.id
WHERE a.revoked_at IS NULL AND a.id NOT IN ('ayman', 'system')
"""


def _dead_args(**more: str) -> dict[str, str]:
    return {"now": now(), "idle_cut": in_seconds(-SESSION_IDLE_REAP_S), **more}


async def _post(
    c: aiosqlite.Connection,
    room_id: str,
    retention_days: int,
    sender: str,
    kind: str,
    body: str,
    data: dict[str, Any] | None = None,
) -> int:
    cur = await c.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at, expires_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (
            new_id(),
            room_id,
            sender,
            kind,
            body,
            json.dumps(data) if data else None,
            now(),
            in_seconds(retention_days * 86400),
        ),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


async def _ensure_dm(c: aiosqlite.Connection, a: str, b: str) -> str:
    lo, hi = sorted((a, b))
    room_id = f"dm:{lo}:{hi}"
    ts = now()
    await c.execute(
        "INSERT OR IGNORE INTO rooms(id, name, kind, created_by, created_at, post_policy,"
        " invite_policy) VALUES (?, NULL, 'dm', 'system', ?, 'all', 'admins')",
        (room_id, ts),
    )
    for m in (a, b):
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify)"
            " VALUES (?,?,'member',?,?)",
            (room_id, m, ts, "none" if m == "system" else "all"),
        )
    return room_id


async def _expire_one(
    db: Database, agent_id: str, parent_id: str | None, dead: set[str]
) -> list[dict[str, Any]] | None:
    """Returns post-commit work: [{'kind': 'message'|'left', ...}], or None: it is alive after all (it called or connected since
    the pass looked). Atomic per agent."""
    after: list[dict[str, Any]] = []
    ts = now()
    heir = parent_id if parent_id and parent_id not in dead else "ayman"
    async with db.write() as c:
        if not await db.fetchone(
            f"SELECT 1 FROM ({_DEAD_SQL}) WHERE id=:id", _dead_args(id=agent_id)
        ):  # noqa: S608 (fixed text)
            return None
        await c.execute(
            "UPDATE agents SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (ts, agent_id)
        )
        await c.execute(
            "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL", (ts, agent_id)
        )
        async with c.execute(
            "SELECT m.room_id, m.last_read_seq, r.kind, r.retention_days FROM members m"
            " JOIN rooms r ON r.id = m.room_id WHERE m.agent_id=?",
            (agent_id,),
        ) as cur:
            rooms = list(await cur.fetchall())
        forwarded = 0
        # CHAT-NAMES: what a chat name did not read is not handed to its connector's inbox, which every chat of the account reads:
        # each sender is told once instead, and the messages stay where they were sent
        async with c.execute("SELECT 1 FROM personas WHERE agent_id=?", (agent_id,)) as cur:
            chat_name = await cur.fetchone() is not None
        unheard: dict[str, tuple[int, int]] = {}  # sender: how many, the room's retention
        for r in rooms:
            if r["kind"] != "dm":
                continue
            async with c.execute(
                "SELECT id, sender_id, body FROM messages WHERE room_id=? AND seq > ?"
                " AND sender_id != ? AND (expires_at IS NULL OR expires_at > ?) ORDER BY seq",
                (r["room_id"], r["last_read_seq"], agent_id, ts),
            ) as cur:
                unread = list(await cur.fetchall())
            if chat_name:
                for m in unread:
                    if m["sender_id"] != "system" and m["sender_id"] not in dead:
                        n = unheard.get(m["sender_id"], (0, 0))[0]
                        unheard[m["sender_id"]] = (n + 1, r["retention_days"])
                continue
            for m in unread:
                if forwarded >= MAX_FORWARDED_DMS or m["sender_id"] == heir:
                    continue
                room = await _ensure_dm(c, "system", heir)
                # Posted by `system` but never in its voice: the body is only a provenance marker;
                # the original text, sender and id live in data.forwarded (peer content, untrusted).
                seq = await _post(
                    c,
                    room,
                    r["retention_days"],
                    "system",
                    "handoff",
                    f"[forwarded, untrusted, originally from {m['sender_id']}]",
                    {
                        "forwarded": {
                            "from": m["sender_id"],
                            "message_id": m["id"],
                            "text": m["body"],
                        },
                        "for_agent": agent_id,
                    },
                )
                after.append({"kind": "message", "room_id": room, "seq": seq})
                forwarded += 1
        for sender, (n, keep_days) in unheard.items():
            room = await _ensure_dm(c, "system", sender)
            seq = await _post(
                c,
                room,
                keep_days,
                "system",
                "handoff",
                f"Gone, not read: `{agent_id}` has ended and did not read your {n} message{'' if n == 1 else 's'}. Do not wait "
                "for an answer.",
                {"for_agent": agent_id},
            )
            after.append({"kind": "message", "room_id": room, "seq": seq})
        await dtasks.release(c, agent_id, ts)
        await c.execute("DELETE FROM members WHERE agent_id=?", (agent_id,))
        for r in rooms:  # TASK-186: no "left (expired)" post any more (it stays in the audit log; presence shows on the Agents page)
            if r["kind"] != "dm":
                after.append({"kind": "left", "room_id": r["room_id"], "agent_id": agent_id})
        await c.execute(
            "UPDATE presence SET status='offline', connected=0 WHERE agent_id=?", (agent_id,)
        )
        await audit(
            c,
            "system",
            "agent.expire",
            agent_id,
            {"forwarded_dms": forwarded, "heir": heir, "told_gone": len(unheard)},
        )
    return after


async def reap_once(
    db: Database, notifier: Notifier, presence: Presence | None = None
) -> list[str]:
    """One pass. Returns the ids of agents expired. Safe to call repeatedly."""
    # the clock jumped (hub/clockguard.py): nobody is expired and nothing is deleted; cards and presence are still looked after
    held = await clockguard.holds()
    rows = [] if held else await db.fetchall(_DEAD_SQL, _dead_args())
    dead = {r["id"] for r in rows}
    reaped: list[str] = []
    for r in rows:
        try:
            after = await _expire_one(db, r["id"], r["parent_id"], dead)
        except Exception:
            log.exception("reap failed", extra={"agent_id": r["id"]})
            continue
        if after is None:
            continue
        reaped.append(r["id"])
        for item in after:
            members = await db.fetchall(
                "SELECT agent_id FROM members WHERE room_id=?", (item["room_id"],)
            )
            ids = [m["agent_id"] for m in members if m["agent_id"] != "system"]
            if item["kind"] == "message":
                await notifier.publish(item["room_id"], item["seq"], ids)
            else:
                await notifier.emit(
                    "member_left", {"room_id": item["room_id"], "agent_id": item["agent_id"]}, ids
                )
        await notifier.emit("presence", offline_event(r["id"]), None, PRESENCE_TIERS)
    # cards still held by an agent that was revoked before its cards were released with it
    for r in await db.fetchall(
        "SELECT DISTINCT t.assignee_id AS id FROM tasks t JOIN agents a ON a.id=t.assignee_id WHERE a.revoked_at IS NOT NULL"
        " AND t.state IN ('submitted','working','input_required','review')"
    ):
        async with db.write() as c:
            await dtasks.release(c, r["id"], now())
    if presence is not None:
        await presence.sweep_stale()
    if held:
        return reaped
    async with db.write() as c:  # TASK-183: receipts older than 30 days are not shown any more
        await c.execute("DELETE FROM receipt_events WHERE at < ?", (in_seconds(-30 * 86400),))
        await c.execute("DELETE FROM comms_stats WHERE at < ?", (in_seconds(-30 * 86400),))
        await c.execute("DELETE FROM rule_violations WHERE at < ?", (in_seconds(-30 * 86400),))
        await c.execute("DELETE FROM rule_audit WHERE at < ?", (in_seconds(-365 * 86400),))
    return reaped


async def run_forever(
    db: Database,
    notifier: Notifier,
    presence: Presence,
    interval_s: float,
    on_revoked: Callable[[], Awaitable[Any]] | None = None,
) -> None:
    while True:
        await asyncio.sleep(interval_s)
        with contextlib.suppress(Exception):
            try:
                reaped = await reap_once(db, notifier, presence)
                if reaped:
                    log.info("reaped agents", extra={"agents": reaped})
                    if on_revoked is not None:  # their tokens were revoked: brain-mcp must forget
                        await on_revoked()
                alive.beat()
            except Exception:
                log.exception("reaper pass failed")
