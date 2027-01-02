"""TASK-203: per-machine health. The host's team supervisor reports numbers every 30 s; the console shows them.

Who may write a host's report: the owner or an admin, or the provisioner identity (hub:provision) whose own `agents.machine` IS that
host. Nobody else, whatever the body says. What is stored is rebuilt field by field from known keys (numbers, a few short strings), so
a report cannot smuggle anything else into the hub; it is the latest state only, no history."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from hub import claude_signin
from hub.auth.audit import audit
from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.conn import Database
from hub.db.util import now
from hub.messages import attention, say_once, system_posts
from hub.rooms.errors import HubError
from hub.teams import common as cm
from hub.teams import identities, sleep

log = logging.getLogger("hub.machines")
OFFLINE_S = 120
DOWN_S = 90  # about three missed 30 s reports: a machine this quiet is asleep, off or unreachable
MAX_METRICS = 4096  # bytes of stored JSON
MAX_BODY = 16 * 1024  # bytes of a report on the wire
MAX_TOP = 3
# RM-1b: the resource manager's picture (resources.json) rides in the same report under "resources". It has its own caps, so a
# long list there can never make the machine's other numbers "too large".
RESOURCE_KEYS = (
    "memory",
    "disk",
    "cpu",
    "gpu",
    "procs",
    "files",
    "network",
    "heat",
    "screen",
    "plan",
    "docker",
)
LEVELS = ("calm", "busy", "tight", "danger")
OWNER_KINDS = ("agent", "team", "app", "system", "unknown", "other")  # other: rows summed
# the manager keeps the whole document under 10,000 bytes; these are only the hub's own bounds
MAX_OWNERS, MAX_LEFTOVERS, MAX_DID = 40, 12, 8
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
# the two machines the owner started with: how they are called, and a place on the Machines page before their first report ("not
# connected"). Not a list of what may be used: a machine is there because it reports (team_hosts)
KNOWN = (("mini", "Mac mini"), ("macbook", "MacBook"))
# The one place that says which machines are meant to run all the time (HUB_ALWAYS_ON_MACHINES, comma-separated). Their silence is an
# outage. Every other machine, a new one too, may sleep: its silence is a state on the page, never an alarm of its own.
ALWAYS_ON = frozenset(
    h.strip().lower()
    for h in os.environ.get("HUB_ALWAYS_ON_MACHINES", "mini").split(",")
    if h.strip()
)
# the machine this hub runs on: while the hub can say anything at all, that one is up
OWN = os.environ.get("HUB_MACHINE", "").strip().lower() or "mini"
HOST_SERVICES = ("hub-node", "team-supervisor")  # what a machine needs to run a team
_NAME = re.compile(r"\w[\w .'()-]{0,39}")
_MAX_BYTES = 2**50


def shown(host: str, metrics: Any = None) -> str:
    """What a machine is called on a page and in a message: the name it reports (HUB_MACHINE_NAME there), else ours, else its id."""
    m = cm.loads(metrics, {}) if isinstance(metrics, str) else metrics
    name = m.get("name") if isinstance(m, dict) else None
    return name or dict(KNOWN).get(host) or host[:1].upper() + host[1:]


async def may_report(db: Database, ctx: AuthContext, host: str) -> bool:
    if cm.is_owner(ctx) or cm.is_admin(ctx):
        return True
    if not identities.is_provisioner(ctx):
        return False
    row = await db.fetchone(
        "SELECT machine FROM agents WHERE id=? AND revoked_at IS NULL", (ctx.agent_id,)
    )
    return bool(row) and row["machine"] == host


PAUSE_KEY = "manager_pause:"  # RM-7, in hub_state: the console's last order for one machine


async def pause_order(db: Database, host: str) -> dict[str, Any] | None:
    """The last Pause or Resume pressed for this machine. Its supervisor writes it into the machine's own pause file."""
    row = await db.fetchone(
        "SELECT value, updated_at FROM hub_state WHERE key=?", (PAUSE_KEY + host,)
    )
    if row is None:
        return None
    return {"paused": row["value"] == "1", "at": row["updated_at"], "by": "Ayman, on the console"}


async def order_pause(db: Database, host: str, paused: bool, by: str) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (PAUSE_KEY + host, "1" if paused else "0", now(), by),
        )
        await audit(c, by, "resources.pause" if paused else "resources.resume", host, None)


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


def _set(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _pct(v: Any) -> float | None:
    ok = isinstance(v, int | float) and not isinstance(v, bool) and 0 <= v <= 100
    return round(float(v), 1) if ok else None


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _dicts(v: Any) -> list[dict[str, Any]]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _resources(v: Any) -> dict[str, Any] | None:
    """The resource manager's picture, rebuilt like the rest of a report. A reading that failed stays absent: never a zero."""
    if not isinstance(v, dict) or not (at := _str(v.get("at"), 40)):
        return None
    level = _dict(v.get("level"))
    readings: dict[str, Any] = {}
    for r in _dicts(v.get("resources")):
        key = r.get("key")
        if key not in RESOURCE_KEYS or key in readings:
            continue
        f = _dict(r.get("forecast"))
        readings[key] = _set(
            {
                "used_pct": _pct(r.get("used_pct")),
                "free": _int(r.get("free")),
                "unit": "bytes" if r.get("unit") == "bytes" else None,
                "text": _str(r.get("text"), 80),
                "out_in_s": _int(f.get("out_in_s"), 0, 10**9),
                "forecast": _str(f.get("text"), 80),
            }
        )
    own = _dict(v.get("self"))
    pause = _dict(v.get("pause"))  # RM-7: what the machine's own pause file says
    held = {}
    if isinstance(pause.get("paused"), bool):
        held = {"pause": {"paused": pause["paused"], "at": _str(pause.get("at"), 40), "by": _str(pause.get("by"), 70)}}  # fmt: skip
    acting = v.get("on")
    members = [  # RM-6: codes of what the machine holds against each member sleeping (hub/teams/sleep.py)
        _set({"agent": who, "why": [c for c in (_str(x, 20) for x in m.get("why") or []) if c][:8], "quiet_s": _int(m.get("quiet_s"), 0, 10**9)})
        for m in _dicts(v.get("members"))
        if (who := _str(m.get("agent"), 70)) and isinstance(m.get("why"), list)
    ][:MAX_OWNERS]  # fmt: skip
    return {
        **held,
        "on": [k for x in (acting[:8] if isinstance(acting, list) else []) if (k := _str(x, 20))],
        **({"members": members} if members else {}),
        "at": at,
        "mode": _str(v.get("mode"), 12),
        "level": _set(
            {
                "name": level.get("name") if level.get("name") in LEVELS else None,
                "since": _str(level.get("since"), 40),
                "why": _str(level.get("why"), 160),
            }
        ),
        "resources": readings,
        "owners": [
            _set(
                {
                    "owner": name,
                    "kind": o.get("kind") if o.get("kind") in OWNER_KINDS else "unknown",
                    "bytes": _int(o.get("bytes")),
                    "procs": _int(o.get("procs"), 0, 10**6),
                    "idle_s": _int(o.get("idle_s"), 0, 10**9),
                }
            )
            for o in _dicts(v.get("owners"))
            if (name := _str(o.get("owner"), 70))
        ][:MAX_OWNERS],
        "leftovers": [
            _set(
                {
                    "what": what,
                    "owner": _str(x.get("owner"), 70),
                    "bytes": _int(x.get("bytes")),
                    "age_s": _int(x.get("age_s"), 0, 10**9),
                    "would": "close" if x.get("would") == "close" else "list",
                    "why": _str(x.get("why"), 160),
                }
            )
            for x in _dicts(v.get("leftovers"))
            if (what := _str(x.get("what"), 80))
        ][:MAX_LEFTOVERS],
        "did": [
            _set(
                {
                    "at": _str(x.get("at"), 40),
                    "what": what,
                    "freed": _int(x.get("freed")),
                    "practice": x.get("practice") is not False,
                }
            )
            for x in _dicts(v.get("did"))
            if (what := _str(x.get("what"), 80))
        ][-MAX_DID:],
        "self": _set({"bytes": _int(own.get("bytes")), "cpu_pct": _pct(own.get("cpu_pct"))}),
    }


def clean(m: Any) -> dict[str, Any]:
    """The stored shape, built from known keys only; anything unknown or out of range is dropped."""
    if not isinstance(m, dict):
        raise HubError(422, "metrics must be an object")
    out: dict[str, Any] = {
        "chip": _str(m.get("chip"), 60),
        "os": _str(m.get("os"), 30),
        "name": n if (n := _str(m.get("name"), 40)) and _NAME.fullmatch(n) else None,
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
    out["resources"] = _resources(m.get("resources"))
    kept = {k: v for k, v in out.items() if v not in (None, [])}
    if (accounts := claude_signin.clean_accounts(m.get("accounts"))) is not None:
        kept["accounts"] = accounts  # [] is stored: it looked and there is none to offer
    return kept


def alarm_source(host: str) -> str | None:
    """Only an always-on machine's alarm is the hub's own outage alarm, which also rings in quiet hours."""
    return attention.HUB if host in ALWAYS_ON else None


async def _tell_owner(
    db: Database,
    notifier: Any,
    host: str,
    text: str,
    first: Callable[[Any], Awaitable[bool]] | None = None,
) -> None:
    await system_posts.notify_owner(
        db,
        notifier,
        f"{host} is overloaded. {text}",
        {"alert": "machine_overload", "host": host},
        cls=attention.INTERRUPT,
        subject=f"overload:{host}",
        source=alarm_source(host),
        first=first,
    )


LEAD_AFTER_S = 1800  # JOBS-LEASE: the waiting agent's team lead hears of it
OWNER_AFTER_S = 7200  # ...and Ayman only this late, once; in his quiet hours it waits: a full queue is no outage


async def _queue_wait(
    db: Database, c: Any, host: str, m: dict[str, Any], prev: dict[str, Any]
) -> list[tuple[str, int, str]]:
    """Tell of a long queue wait. Once per episode each, Ayman by the rule of say_once (an episode: reports in a row that carry a wait, with one over LEAD_AFTER_S), however
    many jobs take their turn at being the oldest. `m` is about to be stored, in the same transaction, and carries who has been told.
    Returns what to publish once it is committed: (room, seq, to whom)."""
    wait, at = m.get("queue"), datetime.now(UTC)
    if not wait:
        await say_once.good(c, "queue_wait", host, at, clear=False)
        return []
    told = dict(prev.get("queue_told") or {})
    if (
        wait["waited_s"] < LEAD_AFTER_S
    ):  # the queue moved on to a younger wait: still the same episode
        if told:
            m["queue_told"] = told
        return []
    out = []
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
        room, seq = await system_posts.insert_agent(
            c,
            lead["a"],
            text + " `agent-job status` shows who holds it.",
            {"alert": "queue_wait", "host": host},
        )
        told["leads"] = [*told.get("leads", []), lead["a"]]
        out.append((room, seq, lead["a"]))
    late = wait["waited_s"] >= OWNER_AFTER_S
    if late and told.get("owner"):  # told by a hub that kept no record
        await say_once.seed(c, "queue_wait", host, at)
    if late:
        told["owner"] = True  # he knows of it, from this report or from one in the last 6 hours
    if late and (await say_once.bad(c, "queue_wait", host, at)).tell:
        top = ", ".join(f"{t['name']} {t['bytes'] / 2**30:.1f} GB" for t in m.get("top", [])[:3])
        seq = await system_posts.dispatch_owner(
            c,
            text + (f" Most memory: {top}." if top else ""),
            {"alert": "queue_wait", "host": host},
            cls=attention.INTERRUPT,
            subject=f"queue-wait:{host}",
        )
        out.append((system_posts.OWNER_ROOM, seq, system_posts.OWNER))
    m["queue_told"] = told
    return out


async def report(
    db: Database, ctx: AuthContext, host: str, metrics: Any, notifier: Any = None
) -> dict[str, Any]:
    if not cm.HOST.match(host):
        raise HubError(422, "bad host")
    if not await may_report(db, ctx, host):
        raise HubError(403, "only this machine's supervisor (or the owner) may report its health")
    clean_m = clean(metrics)
    own = {
        k: v for k, v in clean_m.items() if k not in ("resources", "accounts")
    }  # each has its own caps
    if len(json.dumps(own, separators=(",", ":"))) > MAX_METRICS:
        raise HubError(422, "metrics too large")
    ts = now()
    waits: list[tuple[str, int, str]] = []

    async def store(c: Any) -> bool:
        """True = the owner is to hear of its overload (say_once); while it lasts it is a line in the daily digest
        (vitals.still_on)."""
        began = None
        row = await db.fetchone("SELECT metrics FROM machines WHERE host=?", (host,))
        prev = cm.loads(row["metrics"], {}) if row else {}
        waits.extend(await _queue_wait(db, c, host, clean_m, prev))
        if "resources" not in clean_m and prev.get("resources"):
            clean_m["resources"] = prev[
                "resources"
            ]  # kept with its own time: "not known since ..."
        if (
            "accounts" not in clean_m and "accounts" in prev
        ):  # no look yet since the supervisor started
            clean_m["accounts"] = prev["accounts"]
        if clean_m.get("alert"):
            began = prev.get("alert_told") if prev.get("alert") else None
            clean_m["alert_told"] = began or ts
        await c.execute(
            "INSERT INTO machines(host, last_report_at, metrics) VALUES (?,?,?)"
            " ON CONFLICT(host) DO UPDATE SET last_report_at=excluded.last_report_at, metrics=excluded.metrics",
            (host, ts, json.dumps(clean_m, separators=(",", ":"))),
        )
        at = datetime.now(UTC)
        if clean_m.get("alert"):
            if began:  # told by a hub that kept no record
                await say_once.seed(c, "overload", host, at)
            return (await say_once.bad(c, "overload", host, at)).tell
        await say_once.good(c, "overload", host, at, clear=False)
        return False

    if clean_m.get("alert"):
        # told and remembered in one transaction: a notice that failed is tried again with the next report, and of two reports at
        # the same moment only the first finds no alarm on record
        await _tell_owner(db, notifier, host, clean_m["alert"], store)
    else:
        async with db.write() as c:
            await store(c)
    for room, seq, who in waits:
        await system_posts.published(notifier, room, seq, who)
    await _sleep_practice(db, clean_m.get("resources") if "resources" in (metrics or {}) else None)
    return {"ok": True, "host": host, "at": ts}


async def _sleep_practice(db: Database, res: dict[str, Any] | None) -> None:
    """RM-6: practice lines for the members this report speaks of, when its picture is of now. Never costs the report."""
    at = datetime.now(UTC)
    if not res or not res.get("members") or abs(_age_s(res.get("at") or "", at)) > OFFLINE_S * 2:
        return
    try:
        await sleep.note(db, res["members"], at)
    except Exception:  # noqa: BLE001  practice only: the health report matters more
        log.warning("sleep practice could not be written", exc_info=True)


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


async def names(db: Database) -> dict[str, str]:
    """Every machine that ever reported, by id, with what it is called."""
    rows = await db.fetchall("SELECT host, metrics FROM machines ORDER BY host")
    return {r["host"]: shown(r["host"], r["metrics"]) for r in rows}


async def host_state(db: Database, host: str, at: datetime | None = None) -> dict[str, Any]:
    """Is this host's team-supervisor reporting? `known` = it has reported at least once; `up` = and recently. A host that never
    reported is not "down": nothing was ever running there that the hub could lose."""
    at = at or datetime.now(UTC)
    row = await db.fetchone("SELECT last_report_at, metrics FROM machines WHERE host=?", (host,))
    label = shown(host, row["metrics"] if row else None)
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


ASLEEP = "asleep: the team starts when it wakes"
UNSAID = "an older version runs there: the hub cannot tell whether its services run"


def _not_ready(host: dict[str, Any], metrics: dict[str, Any]) -> str:
    """Why no team can be made on a machine that has reported; "" when one can. A machine that may sleep is judged by its last
    report: the order waits there until it wakes."""
    if not host["up"] and host["host"] in ALWAYS_ON | {OWN}:
        return f"silent since {timefmt.w12(host['since'])}"
    down = (metrics.get("services") or {}).get(
        "down"
    ) or ()  # an older supervisor says nothing: no reason (UNSAID)
    missing = [s for s in HOST_SERVICES if s in down]
    return f"not running there: {', '.join(missing)}" if missing else ""


async def team_hosts(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    """Every machine a team could live on: this hub's own, then each one whose team-supervisor has ever reported. `ready` = a team
    can be ordered there, else `why` says what is missing; `note` = what to know before (it sleeps and the order waits until it
    wakes; it does not say whether its services run). There is no list of names: a new machine is here with its first report."""
    rows = await db.fetchall("SELECT host, metrics FROM machines WHERE host<>?", (OWN,))
    own = await db.fetchone("SELECT metrics FROM machines WHERE host=?", (OWN,))
    out = []
    for host, metrics in [(OWN, own["metrics"] if own else None), *((r["host"], r["metrics"]) for r in rows)]:  # fmt: skip
        st = await host_state(db, host, at)
        # the hub answers, so its own machine is up; before its first report nothing speaks against it
        m = cm.loads(metrics, {})
        why, notes = "", []
        if st["known"]:
            why = _not_ready(st, m)
            notes = [ASLEEP] * (not st["up"]) + [UNSAID] * ("services" not in m)
        out.append({**st, "ready": not why, "why": why, "note": "" if why else "; ".join(notes)})
    return [out[0], *sorted(out[1:], key=lambda h: h["label"].lower())]


async def no_team_there(db: Database, host: str) -> str:
    """Why no team can be made on (or moved to) this machine now; "" when one can."""
    for h in await team_hosts(db):
        if h["host"] == host:
            return "" if h["ready"] else f"{h['label']}: {h['why']}"
    return f"no team-supervisor has reported from {host} yet"


async def away(db: Database, agent_id: str, at: datetime | None = None) -> dict[str, Any] | None:
    """The machine this agent runs on, when that machine is asleep, off or unreachable: it has a supervisor that stopped reporting
    and nothing there shows a sign of life. None for an agent with no machine and for a machine that is awake."""
    at = at or datetime.now(UTC)
    a = await db.fetchone("SELECT machine FROM agents WHERE id=?", (agent_id,))
    if a is None or not a["machine"]:
        return None
    host = await host_state(db, a["machine"], at)
    if not host["known"] or host["up"]:
        return None
    return None if (await _presence(db, at)).get(host["host"], {}).get("live") else host


async def away_line(db: Database, agent_id: str) -> str:
    """The sentence that names the machine as the cause, or nothing."""
    host = await away(db, agent_id)
    if host is None:
        return ""
    since = timefmt.w12(host["since"])
    if host["host"] == OWN:  # the hub answers, so the machine is up
        return f" It runs on {host['label']}, whose team supervisor has been silent since {since}: nothing restarts agents there."
    return f" It runs on {host['label']}, which has been asleep or away since {since}: it can read again when that machine is back."


async def list_machines(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    """Known hosts first, then any other host that has reported. state = online (its supervisor reports) |
    client (no supervisor reporting, but an agent there is live: connected, client only) | offline (nothing live; `last_seen_at`
    says when) | not_connected (never reported, nothing ever seen)."""
    at = at or datetime.now(UTC)
    rows = {
        r["host"]: r
        for r in await db.fetchall("SELECT host, last_report_at, metrics FROM machines")
    }
    here = await _presence(db, at)
    out = []
    for host in [h for h, _ in KNOWN] + sorted(set(rows) - set(dict(KNOWN))):
        row = rows.get(host)
        item: dict[str, Any] = {
            "host": host,
            "name": shown(host, row["metrics"] if row else None),
            "state": "not_connected",
            "last_report_at": None,
            "metrics": {},
            "sessions": here.get(host, {}).get("sessions", 0),
            "live": here.get(host, {}).get("live", 0),
            "last_seen_at": here.get(host, {}).get("seen"),
            "always_on": host in ALWAYS_ON,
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
