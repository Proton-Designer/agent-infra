"""Read receipts for the owner's own messages (TASK-183). Computed server-side from hub facts, never from message text.

Per recipient, newest state wins:  replied > working > read > delivered > sent.
  delivered  a push stream yielded it to the agent (receipt_events), a wake for the agent succeeded after the message,
             or any later state (a read implies delivery).
  read       the agent's room cursor reached the message (receipt_events 'read', written by a trigger on every cursor
             advance), an ack, or an explicit working signal.
  working    read it, has not replied, and shows activity since reading, newer than WORKING_FRESH_S. Activity is the newest
             of: an audit entry by the agent (every MCP tool call and REST write), a message it sent, a reaction it made,
             the explicit `working_on` signal, or a busy heartbeat. A bare heartbeat of an idle agent does not count.
  replied    the agent sent a message in that room after it.
No message content is read or returned: only ids, seq numbers, agent ids and times."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from hub.db.conn import Database
from hub.db.util import now as now_iso
from hub.delivery import queue

WORKING_FRESH_S = 600  # no activity for this long: fall back to "Read <time>"
LIMIT = 30  # own messages per room reported
RANK = {"sent": 0, "delivered": 1, "queued": 1, "read": 2, "working": 3, "replied": 4}
SENT_KINDS = ("text", "task", "handoff")
POLLING = (
    "mcp.read_inbox",
    "mcp.wait_for_message",
    "mcp.whoami",
    "mcp.whois",
    "mcp.list_rooms",
    "mcp.list_agents",
    "mcp.verify_agent",
    "mcp.list_agent_types",
    "mcp.set_status",
)  # reading or checking in is not "working on it"


def _t(s: str | None) -> float:
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


async def record(db: Database, kind: str, seq: int, agent_id: str) -> None:
    """Note that `agent_id` got (delivered) or is on (working) message `seq`. Idempotent per (kind, agent, seq)."""
    async with db.write() as c:
        await c.execute(
            "INSERT INTO receipt_events(room_id, agent_id, kind, seq, at)"
            " SELECT m.room_id, ?, ?, m.seq, ? FROM messages m JOIN members mem"
            " ON mem.room_id = m.room_id AND mem.agent_id = ? WHERE m.seq = ?"
            " AND NOT EXISTS (SELECT 1 FROM receipt_events e WHERE e.kind = ? AND e.agent_id = ? AND e.seq = m.seq)",
            (agent_id, kind, now_iso(), agent_id, seq, kind, agent_id),
        )


async def working_on(db: Database, agent_id: str, message_id: str) -> int:
    """The explicit "I'm on it": the agent (identity from the token) says it read message `message_id` and is acting on it.
    Visible to the agent's room members only; writes no message. Returns the message seq. 404 when it is not visible."""
    from hub.rooms.errors import HubError

    m = await db.fetchone(
        "SELECT m.seq FROM messages m JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = ? WHERE m.id = ?",
        (agent_id, message_id),
    )
    if m is None:
        raise HubError(404, "no such message")
    await _insert_working(db, agent_id, message_id)
    return int(m["seq"])


async def _insert_working(db: Database, agent_id: str, message_id: str) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO receipt_events(room_id, agent_id, kind, seq, at)"
            " SELECT room_id, ?, 'working', seq, ? FROM messages WHERE id = ?",
            (agent_id, now_iso(), message_id),
        )


async def fingerprint(db: Database) -> tuple[Any, ...]:
    """Changes whenever a receipt could have changed (cheap: used by the dashboard stream tick)."""
    r = await db.fetchone(
        "SELECT (SELECT COALESCE(MAX(id),0) FROM receipt_events) AS e,"
        " (SELECT COALESCE(MAX(seq),0) FROM messages) AS m,"
        " (SELECT COALESCE(MAX(at),'') FROM wake_log) AS w,"
        " (SELECT COALESCE(MAX(at),'') FROM audit_log WHERE agent_id != 'ayman' AND action LIKE 'mcp.%') AS a,"
        " (SELECT COALESCE(group_concat(agent_id || status), '') FROM presence WHERE status = 'busy') AS p,"
        " (SELECT COALESCE(group_concat(agent_id || state), '') FROM team_member_state WHERE state IN ('busy','compacting')) AS s"
    )
    return tuple(r) if r else ()


async def activity_at(db: Database, agent_id: str) -> str:
    """Newest sign of life that means 'doing something' (see module docstring)."""
    r = await db.fetchone(
        "SELECT MAX(t) AS t FROM ("
        " SELECT MAX(at) AS t FROM audit_log WHERE agent_id = ?"
        f" AND action NOT IN ({','.join('?' * len(POLLING))})"
        " UNION ALL SELECT MAX(created_at) FROM messages WHERE sender_id = ?"
        " UNION ALL SELECT MAX(created_at) FROM message_reactions WHERE agent_id = ?"
        " UNION ALL SELECT MAX(at) FROM receipt_events WHERE agent_id = ? AND kind = 'working'"
        " UNION ALL SELECT heartbeat_at FROM presence WHERE agent_id = ? AND status = 'busy')",
        (agent_id, *POLLING, agent_id, agent_id, agent_id, agent_id),
    )
    return (r["t"] if r else None) or ""


def _min_at(rows: list[Any], seq: int) -> str:
    c = [x["at"] for x in rows if x["seq"] >= seq]
    return min(c) if c else ""


async def for_room(
    db: Database,
    room_id: str,
    owner: str = "ayman",
    now: float | None = None,
    message_id: str | None = None,
    queued: bool = False,
) -> dict[str, Any]:
    """Receipts of `owner`'s newest own messages in `room_id` (or of `message_id` alone), plus who is working on it right now.
    `queued` (TASK-213, for the console): a message not read yet by a recipient who is mid-turn says so, with an estimate."""
    ts = datetime.now(UTC).timestamp() if now is None else now
    msgs = await db.fetchall(
        "SELECT seq, id, created_at FROM messages WHERE room_id = ? AND sender_id = ?"
        f" AND kind IN ({','.join('?' * len(SENT_KINDS))}) AND (? IS NULL OR id = ?) ORDER BY seq DESC LIMIT ?",
        (room_id, owner, *SENT_KINDS, message_id, message_id, LIMIT),
    )
    members = [
        r["agent_id"]
        for r in await db.fetchall(
            "SELECT agent_id FROM members WHERE room_id = ? AND agent_id != ? ORDER BY agent_id",
            (room_id, owner),
        )
    ]
    out: dict[str, Any] = {"room_id": room_id, "total": len(members), "messages": {}, "working": []}
    if not msgs or not members:
        return out
    lo_seq = min(m["seq"] for m in msgs)
    lo_at = min(m["created_at"] for m in msgs)
    ids = [m["id"] for m in msgs]
    working: dict[str, str] = {}
    per: dict[str, dict[str, Any]] = {
        m["id"]: {"seq": m["seq"], "sent_at": m["created_at"], "recipients": []} for m in msgs
    }
    for a in members:
        ev = await db.fetchall(
            "SELECT kind, seq, at FROM receipt_events WHERE room_id = ? AND agent_id = ? AND seq >= ?",
            (room_id, a, lo_seq),
        )
        by = {k: [e for e in ev if e["kind"] == k] for k in ("delivered", "read", "working")}
        wakes = [
            r["at"]
            for r in await db.fetchall(
                "SELECT at FROM wake_log WHERE agent_id = ? AND ok = 1 AND type != 'suppressed' AND at >= ? ORDER BY at",
                (a, lo_at),
            )
        ]
        acks = {
            r["message_id"]: r["at"]
            for r in await db.fetchall(
                f"SELECT message_id, at FROM acks WHERE agent_id = ? AND message_id IN ({','.join('?' * len(ids))})",
                (a, *ids),
            )
        }
        replies = [
            (r["seq"], r["created_at"])
            for r in await db.fetchall(
                "SELECT seq, created_at FROM messages WHERE room_id = ? AND sender_id = ? AND seq >= ? ORDER BY seq",
                (room_id, a, lo_seq),
            )
        ]
        act = await activity_at(db, a)
        waiting: dict[str, Any] | None = None
        if queued and (await queue.availability(db, a))["state"] == "busy":
            waiting = {"eta_s": await queue.eta_s(db, a)}
        for m in msgs:
            seq, sent = m["seq"], m["created_at"]
            rep = next((at for s, at in replies if s > seq), "")
            read = min(
                [
                    x
                    for x in (
                        _min_at(by["read"], seq),
                        _min_at(by["working"], seq),
                        acks.get(m["id"], ""),
                    )
                    if x
                ]
                or [""]
            )
            dlv = min(
                [
                    x
                    for x in (
                        _min_at(by["delivered"], seq),
                        next((w for w in wakes if w >= sent), ""),
                        read,
                    )
                    if x
                ]
                or [""]
            )
            state = "sent"
            if rep:
                state = "replied"
            elif read and act >= read and ts - _t(act) < WORKING_FRESH_S:
                state = "working"
            elif read:
                state = "read"
            elif dlv:
                state = "delivered"
            if waiting is not None and state in ("sent", "delivered"):
                state = "queued"
            if state == "working":
                working[a] = max(working.get(a, ""), act)
            per[m["id"]]["recipients"].append(
                {
                    "agent": a,
                    "state": state,
                    "delivered_at": dlv or None,
                    "read_at": read or None,
                    "replied_at": rep or None,
                    "active_at": act if state == "working" else None,
                    **({"eta_s": waiting["eta_s"]} if state == "queued" and waiting else {}),
                }
            )
    for m in msgs:
        e = per[m["id"]]
        rs = e["recipients"]
        e["read"] = sum(1 for r in rs if RANK[r["state"]] >= RANK["read"])
        e["delivered"] = sum(1 for r in rs if RANK[r["state"]] >= RANK["delivered"])
        e["replied"] = sum(1 for r in rs if r["state"] == "replied")
        e["working"] = sum(1 for r in rs if r["state"] == "working")
        e["queued"] = sum(1 for r in rs if r["state"] == "queued")
        waits = [r["eta_s"] for r in rs if r["state"] == "queued" and r.get("eta_s") is not None]
        e["eta_s"] = max(waits) if waits else None
        e["state"] = (
            max((r["state"] for r in rs), key=lambda s: RANK[s])
            if len(rs) == 1
            else (
                "read"
                if e["read"] == len(rs)
                else "delivered"
                if e["delivered"] == len(rs)
                else "sent"
            )
        )
        if len(rs) > 1 and e["queued"] and e["state"] in ("delivered", "sent"):
            e["state"] = "queued"
        e["total"] = len(rs)
        out["messages"][m["id"]] = e
    out["working"] = sorted(working)
    return out
