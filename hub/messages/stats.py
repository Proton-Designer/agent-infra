"""Comms measurements (TASK-224): bytes per tool result and per inbox read by agent, and wake latency (a message addressed to an agent
-> the first time it read or was handed it) by agent kind. Numbers and ids only: no message text is stored or returned."""

from __future__ import annotations

import json
from typing import Any

from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import now


async def record(db: Database, agent_id: str, tool: str, result: Any) -> None:
    messages = result.get("messages") if isinstance(result, dict) else None
    if isinstance(result, dict) and isinstance(
        result.get("message"), dict
    ):  # get_message: the follow-up fetch costs too
        messages = [result["message"]]
    size = len(json.dumps(result, ensure_ascii=False, default=str).encode())
    async with db.write() as c:
        await c.execute(
            "INSERT INTO comms_stats(at, agent_id, tool, bytes, messages) VALUES (?,?,?,?,?)",
            (now(), agent_id, tool, size, len(messages) if isinstance(messages, list) else 0),
        )


def _median(values: list[float]) -> float:
    v = sorted(values)
    n = len(v)
    return 0.0 if not n else v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


async def report(db: Database, days: int = 7) -> dict[str, Any]:
    since = in_seconds(-days * 86400)
    tools = [
        dict(r)
        for r in await db.fetchall(
            "SELECT agent_id, tool, COUNT(*) AS calls, SUM(bytes) AS bytes, SUM(messages) AS messages FROM comms_stats WHERE at>?"
            " GROUP BY agent_id, tool ORDER BY SUM(bytes) DESC",
            (since,),
        )
    ]
    for t in tools:
        t["bytes_per_call"] = round(t["bytes"] / t["calls"])
        t["bytes_per_message"] = round(t["bytes"] / t["messages"]) if t["messages"] else None
    rows = await db.fetchall(
        "SELECT a.kind, (julianday((SELECT MIN(e.at) FROM receipt_events e WHERE e.agent_id=mem.agent_id AND e.room_id=m.room_id"
        " AND e.seq>=m.seq AND e.kind IN ('read','delivered'))) - julianday(m.created_at)) * 86400.0 AS s"
        " FROM messages m JOIN rooms r ON r.id=m.room_id JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id!=m.sender_id"
        " JOIN agents a ON a.id=mem.agent_id WHERE m.created_at>? AND a.kind NOT IN ('human','system') AND (r.kind='dm' OR EXISTS"
        " (SELECT 1 FROM json_each(m.mentions) j WHERE j.value=mem.agent_id))",
        (since,),
    )
    by_kind: dict[str, list[float | None]] = {}
    for r in rows:
        by_kind.setdefault(r["kind"], []).append(r["s"])
    latency = {
        kind: {
            "messages": len(v),
            "read": sum(x is not None for x in v),
            "median_s": round(_median([max(x, 0.0) for x in v if x is not None]), 1),
        }
        for kind, v in sorted(by_kind.items())
    }
    return {
        "days": days,
        "tools": tools,
        "wake_latency_by_kind": latency,
        "read_latency_by_kind": await read_latency(db, since),
    }


def _percentile(values: list[float], q: float) -> float:
    """Nearest rank: an observed value, never an average of two."""
    v = sorted(values)
    return v[max(0, -(-int(q * 100) * len(v) // 100) - 1)] if v else 0.0


async def read_latency(db: Database, since: str) -> dict[str, dict[str, Any]]:
    """TASK-234: created -> READ (the cursor, not the push) for messages that are for someone, by the reader's kind."""
    rows = await db.fetchall(
        "SELECT a.kind, (julianday((SELECT MIN(e.at) FROM receipt_events e WHERE e.agent_id=mem.agent_id AND e.room_id=m.room_id"
        " AND e.seq>=m.seq AND e.kind='read')) - julianday(m.created_at)) * 86400.0 AS s"
        " FROM messages m JOIN rooms r ON r.id=m.room_id JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id!=m.sender_id"
        " JOIN agents a ON a.id=mem.agent_id WHERE m.created_at>? AND a.kind NOT IN ('human','system') AND (r.kind='dm' OR EXISTS"
        " (SELECT 1 FROM json_each(m.mentions) j WHERE j.value=mem.agent_id))",
        (since,),
    )
    by_kind: dict[str, list[float | None]] = {}
    for r in rows:
        by_kind.setdefault(r["kind"], []).append(r["s"])
    out = {}
    for kind, v in sorted(by_kind.items()):
        read = [max(x, 0.0) for x in v if x is not None]
        out[kind] = {
            "messages": len(v),
            "read": len(read),
            "p50_s": round(_percentile(read, 0.5), 1) if read else None,
            "p95_s": round(_percentile(read, 0.95), 1) if read else None,
        }
    return out
