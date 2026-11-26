"""TASK-203: per-machine health. The host's team supervisor reports numbers every 30 s; the console shows them.

Who may write a host's report: the owner or an admin, or the provisioner identity (hub:provision) whose own `agents.machine` IS that
host. Nobody else, whatever the body says. What is stored is rebuilt field by field from known keys (numbers, a few short strings), so
a report cannot smuggle anything else into the hub; it is the latest state only, no history."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.db.util import now
from hub.rooms.errors import HubError
from hub.teams import common as cm
from hub.teams import identities

OFFLINE_S = 120
MAX_METRICS = 4096  # bytes of stored JSON
MAX_BODY = 16 * 1024  # bytes of a report on the wire
MAX_TOP = 3
# every machine the teams know about: a never-reported one shows "not connected"
KNOWN = (("mini", "Mac mini"), ("macbook", "MacBook"))
_MAX_BYTES = 2**50


async def may_report(db: Database, ctx: AuthContext, host: str) -> bool:
    if cm.is_owner(ctx) or cm.is_admin(ctx):
        return True
    if not identities.is_provisioner(ctx):
        return False
    row = await db.fetchone(
        "SELECT machine FROM agents WHERE id=? AND revoked_at IS NULL", (ctx.agent_id,)
    )
    return bool(row) and row["machine"] == host


def _int(v: Any, lo: int = 0, hi: int = _MAX_BYTES) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


def _str(v: Any, n: int) -> str | None:
    if not isinstance(v, str):
        return None
    # a lone surrogate is valid JSON but cannot be encoded: it would break every page that shows it
    s = " ".join(v.encode("utf-8", "replace").decode().split())[:n]
    return s or None


def _ints(v: Any, keys: tuple[str, ...]) -> dict[str, int] | None:
    if not isinstance(v, dict):
        return None
    out = {k: n for k in keys if (n := _int(v.get(k))) is not None}
    return out or None


def clean(m: Any) -> dict[str, Any]:
    """The stored shape, built from known keys only; anything unknown or out of range is dropped."""
    if not isinstance(m, dict):
        raise HubError(422, "metrics must be an object")
    out: dict[str, Any] = {
        "chip": _str(m.get("chip"), 60),
        "os": _str(m.get("os"), 30),
        "power": _str(m.get("power"), 20),
        "cores": _int(m.get("cores"), 1, 1024),
        "mem_total": _int(m.get("mem_total"), 1),
        "uptime_s": _int(m.get("uptime_s"), 0, 10**9),
        "free_pct": _int(m.get("free_pct"), 0, 100),
        "cpu_pct": _int(m.get("cpu_pct"), 0, 100),
        "pressure": m.get("pressure") if m.get("pressure") in (1, 2, 4) else None,
        "memory": _ints(m.get("memory"), ("apps", "wired", "compressed", "cache", "free")),
        "swap": _ints(m.get("swap"), ("total", "used")),
        "disk": _ints(m.get("disk"), ("free", "total")),
    }
    load = m.get("load")
    if isinstance(load, list):
        out["load"] = [
            round(float(x), 2) for x in load[:3] if isinstance(x, int | float) and 0 <= x < 10**5
        ]
    top = m.get("top")
    if isinstance(top, list):
        out["top"] = [
            {"name": name, "bytes": size}
            for t in top[:MAX_TOP]
            if isinstance(t, dict)
            and (name := _str(t.get("name"), 40))
            and "/" not in name
            and (size := _int(t.get("bytes"))) is not None
        ]
    return {k: v for k, v in out.items() if v not in (None, [])}


async def report(db: Database, ctx: AuthContext, host: str, metrics: Any) -> dict[str, Any]:
    if not cm.HOST.match(host):
        raise HubError(422, "bad host")
    if not await may_report(db, ctx, host):
        raise HubError(403, "only this machine's supervisor (or the owner) may report its health")
    stored = json.dumps(clean(metrics), separators=(",", ":"))
    if len(stored) > MAX_METRICS:
        raise HubError(422, "metrics too large")
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO machines(host, last_report_at, metrics) VALUES (?,?,?)"
            " ON CONFLICT(host) DO UPDATE SET last_report_at=excluded.last_report_at, metrics=excluded.metrics",
            (host, ts, stored),
        )
    return {"ok": True, "host": host, "at": ts}


async def _sessions(db: Database, at: datetime) -> dict[str, int]:
    """Live Claude Code sessions per machine: the hub's own presence (connected or seen in the last 120 s), by the agent's `machine`."""
    cutoff = (
        datetime.fromtimestamp(at.timestamp() - OFFLINE_S, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    rows = await db.fetchall(
        "SELECT a.machine, COUNT(*) AS n FROM agents a JOIN presence p ON p.agent_id=a.id WHERE a.revoked_at IS NULL"
        " AND a.kind IN ('claude_code','subagent') AND a.machine IS NOT NULL AND p.status IN ('idle','busy','blocked')"
        " AND (p.connected=1 OR p.heartbeat_at > ?) GROUP BY a.machine",
        (cutoff,),
    )
    return {r["machine"]: r["n"] for r in rows}


def _age_s(iso: str, at: datetime) -> float:
    try:
        return (at - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return float("inf")


async def list_machines(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    """Known hosts first, then any other host that has reported. state = online | offline | not_connected (never reported)."""
    at = at or datetime.now(UTC)
    rows = {
        r["host"]: r
        for r in await db.fetchall("SELECT host, last_report_at, metrics FROM machines")
    }
    names = dict(KNOWN)
    sessions = await _sessions(db, at)
    out = []
    for host in [h for h, _ in KNOWN] + sorted(set(rows) - set(names)):
        row = rows.get(host)
        item: dict[str, Any] = {
            "host": host,
            "name": names.get(host, host),
            "state": "not_connected",
            "last_report_at": None,
            "metrics": {},
            "sessions": sessions.get(host, 0),
        }
        if row:
            item["state"] = (
                "online" if _age_s(row["last_report_at"], at) <= OFFLINE_S else "offline"
            )
            item["last_report_at"] = row["last_report_at"]
            item["metrics"] = cm.loads(row["metrics"], {})
        out.append(item)
    return out
