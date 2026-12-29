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
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError
from hub.teams import common as cm
from hub.teams import identities

OFFLINE_S = 120
DOWN_S = 90  # about three missed 30 s reports: a machine this quiet is asleep, off or unreachable
MAX_METRICS = 4096  # bytes of stored JSON
MAX_BODY = 16 * 1024  # bytes of a report on the wire
MAX_TOP = 3
# CONNECTOR-RENAME: the short names of the core LaunchAgents a supervisor may say are down (hub_teams/host_metrics.py CORE_SERVICES has
# the same names per machine; a test pins that). Anything else in a report is dropped.
CORE_NAMES = frozenset(
    {
        "hub",
        "hub-node",
        "neo4j",
        "brain-mcp",
        "brain-indexer",
        "librarian",
        "tailscaled",
        "team-supervisor",
    }
)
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
    out["alert"] = _str(
        m.get("alert"), 300
    )  # RUNAWAY-GUARD C: the supervisor says the machine has been overloaded
    hogs = m.get("hogs")
    if isinstance(hogs, list):
        out["hogs"] = [
            {"owner": _str(h.get("owner"), 70) or "", "name": name, "pct": pct}
            for h in hogs[:MAX_TOP]
            if isinstance(h, dict)
            and (name := _str(h.get("name"), 80))
            and (pct := _int(h.get("pct"), 0, 100000)) is not None
        ]
    q = m.get("queue")  # JOBS-LEASE: the oldest job waiting in this machine's agent-job queue
    if isinstance(q, dict) and (waited := _int(q.get("waited_s"), 0, 10**8)) is not None:
        out["queue"] = {
            "who": _str(q.get("who"), 70) or "?",
            "lane": _str(q.get("lane"), 10) or "?",
            "waited_s": waited,
            "why": _str(q.get("why"), 120) or "",
        }
    svc = m.get("services")
    if isinstance(svc, dict) and isinstance(svc.get("down"), list):
        out[
            "services"
        ] = {  # [] is stored: it says the supervisor looked and every core service runs
            "down": sorted({d for d in svc["down"] if isinstance(d, str) and d in CORE_NAMES})
        }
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


ALERT_REPEAT_S = 3600.0  # an overload that goes on is said again this often


async def _tell_owner(db: Database, notifier: Any, host: str, text: str) -> None:
    await system_posts.notify_owner(
        db,
        notifier,
        f"{host} is overloaded. {text}",
        {"alert": "machine_overload", "host": host},
        cls=attention.INTERRUPT,
        subject=f"overload:{host}",
        source=attention.HUB,
    )


LEAD_AFTER_S = 1800  # JOBS-LEASE: the waiting agent's team lead hears of it
OWNER_AFTER_S = 7200  # ...and Ayman only this late, once


async def _queue_wait(
    db: Database, notifier: Any, host: str, m: dict[str, Any], prev: dict[str, Any]
) -> None:
    """Tell of a long queue wait. Once per episode each (an episode: reports in a row that carry a wait, with one over LEAD_AFTER_S), however
    many jobs take their turn at being the oldest. `m` is about to be stored and carries who has been told."""
    wait = m.get("queue")
    if not wait:
        return
    if (
        wait["waited_s"] < LEAD_AFTER_S
    ):  # the queue moved on to a younger wait: still the same episode
        if prev.get("queue_told"):
            m["queue_told"] = prev["queue_told"]
        return
    told = dict(prev.get("queue_told") or {})
    text = (
        f"{wait['who']} has waited {wait['waited_s'] // 60} min for the {wait['lane']} lane on {host}"
        f"{' (' + wait['why'] + ')' if wait['why'] else ''}."
    )
    lead = await db.fetchone(
        "SELECT t.lead_agent_id AS a FROM team_members m JOIN teams t ON t.id=m.team_id"
        " WHERE m.agent_id=? AND m.removed_at IS NULL AND t.lead_agent_id IS NOT NULL LIMIT 1",
        (wait["who"],),
    )
    if lead and lead["a"] not in told.get("leads", []):
        async with db.write() as c:
            room, seq = await system_posts.insert_agent(
                c,
                lead["a"],
                text + " `agent-job status` shows who holds it.",
                {"alert": "queue_wait", "host": host},
            )
        told["leads"] = [*told.get("leads", []), lead["a"]]
        if notifier is not None:
            await notifier.publish(room, seq, [lead["a"]])
    if wait["waited_s"] >= OWNER_AFTER_S and not told.get("owner"):
        top = ", ".join(f"{t['name']} {t['bytes'] / 2**30:.1f} GB" for t in m.get("top", [])[:3])
        await system_posts.notify_owner(
            db,
            notifier,
            text + (f" Most memory: {top}." if top else ""),
            {"alert": "queue_wait", "host": host},
            cls=attention.INTERRUPT,
            subject=f"queue-wait:{host}",
            source=attention.HUB,
        )
        told["owner"] = True
    m["queue_told"] = told


async def report(
    db: Database, ctx: AuthContext, host: str, metrics: Any, notifier: Any = None
) -> dict[str, Any]:
    if not cm.HOST.match(host):
        raise HubError(422, "bad host")
    if not await may_report(db, ctx, host):
        raise HubError(403, "only this machine's supervisor (or the owner) may report its health")
    stored = json.dumps(clean(metrics), separators=(",", ":"))
    if len(stored) > MAX_METRICS:
        raise HubError(422, "metrics too large")
    ts = now()
    tell = ""
    clean_m = json.loads(stored)
    row = await db.fetchone("SELECT metrics FROM machines WHERE host=?", (host,))
    prev = cm.loads(row["metrics"], {}) if row else {}
    if clean_m.get(
        "alert"
    ):  # the owner hears of it when it starts and then once an hour while it lasts
        last = prev.get("alert_told") if prev.get("alert") else None
        age = (
            datetime.fromisoformat(ts).timestamp() - datetime.fromisoformat(last).timestamp()
            if last
            else None
        )
        if age is None or age >= ALERT_REPEAT_S:
            tell, clean_m["alert_told"] = clean_m["alert"], ts
        else:
            clean_m["alert_told"] = last
    await _queue_wait(db, notifier, host, clean_m, prev)
    stored = json.dumps(clean_m, separators=(",", ":"))
    async with db.write() as c:
        await c.execute(
            "INSERT INTO machines(host, last_report_at, metrics) VALUES (?,?,?)"
            " ON CONFLICT(host) DO UPDATE SET last_report_at=excluded.last_report_at, metrics=excluded.metrics",
            (host, ts, stored),
        )
    if tell:
        await _tell_owner(db, notifier, host, tell)
    return {"ok": True, "host": host, "at": ts}


async def _presence(db: Database, at: datetime) -> dict[str, dict[str, Any]]:
    """Per machine, from the hub's own presence (connected or seen in the last 120 s), by the agent's `machine`:
    `sessions` = live Claude Code sessions, `live` = every live agent (a machine with no supervisor is still connected
    while any of them is), `seen` = the newest sign of life of any agent there."""
    cutoff = (
        datetime.fromtimestamp(at.timestamp() - OFFLINE_S, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    rows = await db.fetchall(
        "SELECT a.machine, COUNT(*) AS live, SUM(a.kind IN ('claude_code','subagent')) AS sessions,"
        " MAX(p.heartbeat_at) AS seen FROM agents a JOIN presence p ON p.agent_id=a.id WHERE a.revoked_at IS NULL"
        " AND a.machine IS NOT NULL AND p.status IN ('idle','busy','blocked')"
        " AND (p.connected=1 OR p.heartbeat_at > ?) GROUP BY a.machine",
        (cutoff,),
    )
    out = {
        r["machine"]: {"live": r["live"], "sessions": r["sessions"] or 0, "seen": r["seen"]}
        for r in rows
    }
    for r in await db.fetchall(  # agents that were here once: "last seen" for a machine nothing is live on
        "SELECT a.machine, MAX(p.heartbeat_at) AS seen FROM agents a JOIN presence p ON p.agent_id=a.id"
        " WHERE a.revoked_at IS NULL AND a.machine IS NOT NULL AND p.heartbeat_at IS NOT NULL GROUP BY a.machine"
    ):
        out.setdefault(r["machine"], {"live": 0, "sessions": 0, "seen": r["seen"]})
    return out


def _age_s(iso: str, at: datetime) -> float:
    try:
        return (at - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return float("inf")


async def host_state(db: Database, host: str, at: datetime | None = None) -> dict[str, Any]:
    """Is this host's team-supervisor reporting? `known` = it has reported at least once; `up` = and recently. A host that never
    reported is not "down": nothing was ever running there that the hub could lose."""
    at = at or datetime.now(UTC)
    row = await db.fetchone("SELECT last_report_at FROM machines WHERE host=?", (host,))
    label = dict(KNOWN).get(host, host)
    if not row:
        return {"host": host, "label": label, "known": False, "up": False, "since": None}
    last = row["last_report_at"]
    return {
        "host": host,
        "label": label,
        "known": True,
        "up": _age_s(last, at) <= DOWN_S,
        "since": last,
    }


async def list_machines(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    """Known hosts first, then any other host that has reported. state = online (its supervisor reports) |
    client (no supervisor reporting, but an agent there is live: connected, client only) | offline (nothing live; `last_seen_at`
    says when) | not_connected (never reported, nothing ever seen)."""
    at = at or datetime.now(UTC)
    rows = {
        r["host"]: r
        for r in await db.fetchall("SELECT host, last_report_at, metrics FROM machines")
    }
    names = dict(KNOWN)
    here = await _presence(db, at)
    out = []
    for host in [h for h, _ in KNOWN] + sorted(set(rows) - set(names)):
        row = rows.get(host)
        item: dict[str, Any] = {
            "host": host,
            "name": names.get(host, host),
            "state": "not_connected",
            "last_report_at": None,
            "metrics": {},
            "sessions": here.get(host, {}).get("sessions", 0),
            "live": here.get(host, {}).get("live", 0),
            "last_seen_at": here.get(host, {}).get("seen"),
        }
        if row:
            item["state"] = (
                "online" if _age_s(row["last_report_at"], at) <= OFFLINE_S else "offline"
            )
            item["last_report_at"] = row["last_report_at"]
            item["metrics"] = cm.loads(row["metrics"], {})
            item["last_seen_at"] = max(row["last_report_at"], item["last_seen_at"] or "")
        if item["state"] != "online":
            if item["live"]:
                item["state"] = "client"
            elif item["last_seen_at"]:
                item["state"] = "offline"
        out.append(item)
    return out
