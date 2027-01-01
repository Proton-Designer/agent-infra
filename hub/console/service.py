"""Control Center read models (docs/70-control-center.md §3, §6): the status bar, the needs-you list and the
Overview. Read-only SQL plus small cached probes; no secrets, token hashes or message bodies beyond the
escaped snippets the dashboard already shows. Nothing here is mounted on the public app."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub.agents import services
from hub.auth.deps import AuthContext
from hub.collectors import config as collect
from hub.console.text import reveal
from hub.db.conn import Database
from hub.domains.mode import board_mode
from hub.goals import service as goals
from hub.limits import Limits
from hub.oauth import service as oauth
from hub_teams import agent_homes

OK, WARN, BAD, OFF = "ok", "warn", "bad", "off"
HEALTH_TTL_S = 15.0
SLOW_TTL_S = 60.0
ONLINE = ("idle", "busy", "blocked")
OPS_ALERT_HOURS = 24
BACKUP_WARN_H, BACKUP_BAD_H = 30.0, 72.0
BACKUP_NAME = re.compile(r"^hub-\d{8}T\d{6}Z\.db$")
OPS_TEXT_MAX = 280
ACK_KINDS = ("ops_alert",)
Probe = Callable[[], dict[str, tuple[bool, str]]]


def trunc(text: str, n: int = OPS_TEXT_MAX) -> str:
    return reveal(text if len(text) <= n else text[: n - 1] + "\u2026")


def default_probe() -> dict[str, tuple[bool, str]]:
    """Loopback /healthz of hub-adjacent services + Neo4j bolt (the pieces of ops.health that are cheap)."""
    try:
        from ops import health
    except ImportError:  # ops not installed: everything shows as unknown
        return {}
    out: dict[str, tuple[bool, str]] = {}
    for name, url in health.CHECKS:
        h = health.http_ok(url, 1.5)
        if not h.ok:  # one retry: a service busy for a moment (the indexer mid-pass) is not "down"
            h = health.http_ok(url, 1.5)
        out[name] = (h.ok, h.detail)
    import socket

    try:
        with socket.create_connection(health.NEO4J, timeout=1.5):
            out["neo4j"] = (True, "bolt accepting")
    except OSError as e:
        out["neo4j"] = (False, type(e).__name__)
    return out


class Cache:
    """Tiny TTL cache keyed by name (health 15 s, backups 60 s): the page is polled by HTMX every few seconds."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._v: dict[str, tuple[float, Any]] = {}

    async def get(self, key: str, ttl: float, make: Callable[[], Any]) -> Any:
        t = self._clock()
        hit = self._v.get(key)
        if hit and t - hit[0] < ttl:
            return hit[1]
        val = await asyncio.to_thread(make)
        self._v[key] = (t, val)
        return val


def _cache(app_state: Any) -> Cache:
    c = getattr(app_state, "console_cache", None)
    if c is None:
        c = app_state.console_cache = Cache()
    return c


def ago(ts: str | None, now: datetime | None = None) -> str:
    """'12 m', '3 h', '2 d' (never a raw ISO timestamp on a card)."""
    if not ts:
        return "never"
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return "?"
    s = max(0, int(((now or datetime.now(UTC)) - t).total_seconds()))
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{round(s / 60)} m"
    if s < 172800:
        return f"{round(s / 3600)} h"
    return f"{s // 86400} d"


def backup_dir(db_path: str) -> Path:
    p = Path(db_path).expanduser().resolve().parent  # <data>/hub
    return p.parent / "backups" / "hub"


def newest_backup(db_path: str) -> float | None:
    d = backup_dir(db_path)
    try:
        times = [
            f.stat().st_mtime
            for f in d.iterdir()
            if f.is_file()
            and BACKUP_NAME.match(
                f.name
            )  # ops/backup.py's `hub-<UTC>.db`; not .partial, not strays
        ]
    except OSError:
        return None
    return max(times) if times else None


SERVICES_TTL_S = 30.0
_STATE = {"ok": OK, "warn": WARN, "down": BAD, "off": OFF}


def service_files(db_path: str) -> dict[str, Any]:
    """The file-side facts of the services row builders (plists present, the worker's ledger, tailscaled's socket): plain
    file reads and one unix-socket connect, run in the cache's thread. NEVER launchctl or any subprocess."""
    from ops import services as sv
    from ops.paths import layout

    lay = layout()
    hub_dir = Path(db_path).expanduser().resolve().parent
    if hub_dir.name == "hub":  # <data>/hub/hub.db -> the data dir the services were installed under
        lay = type(lay)(home=lay.home, data=hub_dir.parent, logs=lay.logs, agents=lay.agents)
    return {
        "installed": {k: sv.installed(lay, k) for k in sv.LABELS},
        "ledger": sv.ledger_facts(lay),
        "socket": sv.tailscaled_socket_ok(lay),
    }


async def service_rows(db: Database, app_state: Any, now: datetime | None = None) -> list[Any]:
    """hub-node, mini-worker, selftest, our Neo4j agent, tailscaled as ops.services rows (launchd unknown here): the files via
    the health cache's thread, the DB facts with the same SQL as `prod.sh status`, both cached (SERVICES_TTL_S)."""
    from ops import services as sv

    now = now or datetime.now(UTC)
    files = await _cache(app_state).get(
        "service_files", SERVICES_TTL_S, lambda: service_files(app_state.settings.db_path)
    )
    hit = getattr(app_state, "console_service_db", None)
    t = time.monotonic()
    if hit and t - hit[0] < SERVICES_TTL_S:
        nodes, wake, task, line = hit[1]
    else:

        async def one(sql: str) -> dict[str, Any] | None:
            r = await db.fetchone(sql)
            return dict(r) if r else None

        try:
            nodes = [dict(r) for r in await db.fetchall(sv.NODE_SQL)]
            wake, task, line = (
                await one(sv.WAKE_SQL),
                await one(sv.TASK_SQL),
                await one(sv.SELFTEST_SQL),
            )
        except Exception:  # never break the status bar over a read model
            nodes = wake = task = line = None
        app_state.console_service_db = (t, (nodes, wake, task, line))
    ins = files["installed"]
    return [
        sv.node_row(ins["hub-node"], None, False, nodes, wake, now),
        sv.worker_row(ins["mini-worker"], None, False, files["ledger"], task, now),
        sv.selftest_row(ins["selftest"], None, False, line, now),
        sv.neo4j_agent_row(ins["neo4j-agent"], None, False),
        sv.tailscaled_row(ins["tailscaled"], None, False, files["socket"]),
    ]


def _service_items(rows: list[Any]) -> list[dict[str, str]]:
    """Status-bar items: node / worker / selftest whenever installed; neo4j agent and tailscaled only when something is off."""
    items = []
    for r in rows:
        if r.state == "off":
            continue
        if r.name in ("neo4j-agent", "tailscaled") and r.state == "ok":
            continue
        text = {"ok": "\u2713", "warn": "check", "down": "down"}[r.state]
        if r.name == "mini-worker":
            m = re.search(r"runs (\d+)/(\d+)", r.detail)
            text = f"{m.group(1)}/{m.group(2)}" if m and r.state != "down" else text
        elif r.name == "selftest" and r.state != "ok":
            text = "FAIL" if "FAIL" in r.detail else text
        label = {"hub-node": "node", "mini-worker": "worker", "neo4j-agent": "neo4j agent"}.get(
            r.name, r.name
        )
        # these rows come from the hub's DB and plain files only (launchd is never asked on a request path): say so, so a green
        # chip is not read as "launchd confirms it is running"
        tip = f"{r.detail} (read from the hub DB and files; launchd not asked: prod.sh status checks it)"
        items.append(_item(r.name, label, _STATE[r.state], text, tip=tip))
    return items


async def _status_of(obj: Any) -> dict[str, Any] | None:
    if obj is None:
        return None
    try:
        return await obj.status()
    except Exception:  # a broken bridge must not break the console
        return {"error": True}


def _item(
    key: str, label: str, state: str, text: str, href: str = "", tip: str = ""
) -> dict[str, str]:
    return {"key": key, "label": label, "state": state, "text": text, "href": href, "tip": tip}


EXPIRED_LINE = re.compile(r"^agent \S{1,80} left \(expired\)\.?$")
# Senders whose DMs are test/throwaway traffic: the red team, validators, e2e probes, and any agent that is already revoked.
TEST_SENDER = re.compile(r"^(redteam|val-|e2e|test-|jarvis-e2e|jarvis-peer-test)")


async def unread_dms(db: Database, owner_id: str) -> dict[str, Any]:
    """Unread DMs to the owner, per sender, split into real agents and test traffic (revoked or throwaway ids)."""
    rows = await db.fetchall(
        "SELECT m.sender_id AS id, mb.room_id AS room, COUNT(*) AS n, a.revoked_at AS revoked FROM members mb"
        " JOIN rooms r ON r.id=mb.room_id AND r.kind='dm'"
        " JOIN messages m ON m.room_id=mb.room_id AND m.seq > mb.last_read_seq AND m.sender_id != mb.agent_id AND "
        + services.not_automatic("m.sender_id")
        + ""
        " LEFT JOIN agents a ON a.id=m.sender_id WHERE mb.agent_id=? GROUP BY m.sender_id, mb.room_id ORDER BY n DESC",
        (owner_id,),
    )
    real, test = [], []
    for r in rows:
        entry = {
            "id": reveal(r["id"])[:60],
            "n": r["n"],
            "href": f"/dashboard/channels/{r['room']}",
        }
        (test if r["revoked"] or TEST_SENDER.match(r["id"]) else real).append(entry)
    return {"real": real, "test": test, "total": sum(e["n"] for e in real + test)}


async def unread_for_him(db: Database, owner_id: str) -> dict[str, int]:
    """NIGHT-18, the one source of "unread" on the Chat badge and above the chat list: per room, the unread messages TO him (a direct
    message) or naming him (in a group of his). What agents say among themselves, and the system's feeds, are not in it."""
    rows = await db.fetchall(
        "SELECT mb.room_id AS room, m.sender_id AS id, COUNT(*) AS n, a.revoked_at AS revoked FROM members mb"
        " JOIN rooms r ON r.id=mb.room_id AND r.archived_at IS NULL AND NOT (r.kind='channel' AND r.created_by='system')"
        " JOIN messages m ON m.room_id=mb.room_id AND m.seq > mb.last_read_seq AND m.sender_id != mb.agent_id AND "
        + services.not_automatic("m.sender_id")
        + " AND (r.kind='dm' OR EXISTS (SELECT 1 FROM json_each(COALESCE(m.mentions, '[]')) x WHERE x.value=mb.agent_id))"
        " LEFT JOIN agents a ON a.id=m.sender_id WHERE mb.agent_id=? GROUP BY mb.room_id, m.sender_id",
        (owner_id,),
    )
    out: dict[str, int] = {}
    for r in rows:
        if not (r["revoked"] or TEST_SENDER.match(r["id"])):
            out[r["room"]] = out.get(r["room"], 0) + r["n"]
    return out


async def mark_test_dms_read(db: Database, owner_id: str) -> int:
    """Advance the owner's read cursor in the DM rooms of TEST senders only (never a real agent's DM). Returns rooms touched."""
    rows = await db.fetchall(
        "SELECT mb.room_id AS room, m.sender_id AS id, MAX(m.seq) AS top, a.revoked_at AS revoked FROM members mb"
        " JOIN rooms r ON r.id=mb.room_id AND r.kind='dm'"
        " JOIN messages m ON m.room_id=mb.room_id AND m.seq > mb.last_read_seq AND m.sender_id != mb.agent_id AND "
        + services.not_automatic("m.sender_id")
        + ""
        " LEFT JOIN agents a ON a.id=m.sender_id WHERE mb.agent_id=? GROUP BY mb.room_id, m.sender_id",
        (owner_id,),
    )
    by_room: dict[str, list[Any]] = {}
    for r in rows:
        by_room.setdefault(r["room"], []).append(r)
    touched = 0
    async with db.write() as c:
        for room, rs in by_room.items():
            if not all(r["revoked"] or TEST_SENDER.match(r["id"]) for r in rs):
                continue  # a real agent also has unread here: leave the room alone
            await c.execute(
                "UPDATE members SET last_read_seq = MAX(last_read_seq, ?) WHERE room_id=? AND agent_id=?",
                (max(r["top"] for r in rs), room, owner_id),
            )
            touched += 1
    return touched


async def needs_you(db: Database, app_state: Any, owner_id: str) -> list[dict[str, Any]]:
    """The computed inbox (docs/70 §3). Each item: kind, text (constant or escaped data), ref (for ack), href."""
    items: list[dict[str, Any]] = []
    s = app_state.settings
    if await Limits.is_paused(db):
        items.append(
            {
                "kind": "paused",
                "text": "The hub is paused: only ayman can send.",
                "ref": None,
                "href": "/dashboard/security#pause-tile",  # the one pause control
            }
        )
    if s.public_oauth_enabled:
        for p in await oauth.pending(db):
            items.append({"kind": "oauth", "text": f"{p['host'] or p['client_name']}{' (self-registered, unverified)' if p.get('registered') else ''} wants to connect (code {p['code']})",
                          "ref": None, "href": "/dashboard/security#oauth-section"})  # fmt: skip
    from hub.teams import delivery, reports

    for d in [
        *await delivery.needs_a_look(db),
        *await reports.waiting_on_ayman(db),
    ]:  # TASK-210: a directive nobody is working
        items.append(
            {
                "kind": "directive",
                # one card per directive AND problem: dismissing one never hides the next
                "key": f"directive:{d['directive_id']}:{hashlib.sha256(d['why'].encode()).hexdigest()[:8]}",
                "text": f"Project “{reveal(d['title'])}”: {d['why']}",
                "ref": None,
                "href": "/dashboard/work",
            }
        )
    for r in await db.fetchall(
        "SELECT t.message_id, t.assignee_id, m.body, m.data FROM tasks t JOIN messages m ON m.id=t.message_id"
        " WHERE t.state='input_required' ORDER BY t.updated_at DESC LIMIT 10"
    ):
        from hub.dashboard.router import _task_title

        who = f" ({r['assignee_id']})" if r["assignee_id"] else ""
        items.append({"kind": "task", "text": f"Task “{reveal(_task_title(r['body'], r['data']))}” is waiting for input{who}",
                      "ref": None, "href": "/dashboard/work"})  # fmt: skip
    from hub.console.setup import steps_left

    left = await steps_left(db, app_state)
    if left:
        items.append({"kind": "setup", "text": f"Setup: {left} step{'s' if left != 1 else ''} left",
                      "ref": None, "href": "/dashboard/setup"})  # fmt: skip
    dm = await unread_dms(db, owner_id)
    if dm["total"]:
        real_n = sum(s_["n"] for s_ in dm["real"])
        head = ", ".join(f"{s_['n']} {s_['id']}" for s_ in dm["real"][:4])
        more = len(dm["real"]) - 4
        text = (
            f"{real_n} unread direct message(s): {head}{f' +{more} more' if more > 0 else ''}"
            if dm["real"]
            else f"{dm['total']} unread direct message(s), all from test traffic"
        )
        items.append(
            {
                "kind": "dm",
                "text": text,
                "ref": None,
                "href": "",
                "senders": dm["real"],
                "test": dm["test"] if dm["test"] else None,
                "test_n": sum(s_["n"] for s_ in dm["test"]),
            }
        )
    acked = await goals.acked(db, owner_id, "ops_alert")
    since = (
        (datetime.now(UTC) - timedelta(hours=OPS_ALERT_HOURS))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    expired: list[str] = []
    for r in await db.fetchall(
        "SELECT id, body, created_at, json_extract(data,'$.alert') AS alert FROM messages"
        " WHERE room_id IN ('room-ops','dm:ayman:system') AND kind='system' AND (created_at > ? OR json_extract(data,'$.open')=1)"
        " AND COALESCE(json_extract(data,'$.alert'),'') != 'daily_digest' ORDER BY json_extract(data,'$.open') IS 1 DESC, seq DESC LIMIT 60",
        (since,),
    ):
        if r["id"] in acked or str(r["alert"] or "").endswith("_recovered"):
            continue  # already seen, or an all-clear notice that needs no action
        if EXPIRED_LINE.match(
            r["body"] or ""
        ):  # one line for all "agent X left (expired)" notices (below)
            expired.append(r["id"])
            continue
        items.append(
            {
                "kind": "ops",
                "text": trunc(r["body"]),
                "ref": r["id"],
                "href": "",
                "ack": "ops_alert",
            }
        )
    if expired:
        items.append(
            {
                "kind": "ops",
                "text": f"{len(expired)} expired session agent{'s' if len(expired) != 1 else ''} (they ended on their own)",
                "ref": expired[0],
                "refs": expired[:50],
                "href": "",
                "ack": "ops_alert",
            }
        )
    from hub.console.dod import dod_view

    n_dod = (await dod_view(db, app_state))["bad"]
    if n_dod:
        items.append({"kind": "dod", "text": f"Definition of done: {n_dod} item{'s' if n_dod != 1 else ''} stale or failing",
                      "ref": None, "href": "/dashboard/security#dod"})  # fmt: skip
    ring = await _status_of(getattr(getattr(app_state, "slack_bridge", None), "ringer", None))
    if ring and ring.get("session") == "expired":
        items.append(
            {
                "kind": "ring",
                "text": "The Spectre ring session expired: refresh it and restart.",
                "ref": None,
                "href": "",
            }
        )
    return items


async def status_bar(
    db: Database, app_state: Any, owner_id: str, needs: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    s = app_state.settings
    cache = _cache(app_state)
    probe: Probe = getattr(app_state, "console_probe", None) or default_probe
    health = await cache.get("health", HEALTH_TTL_S, probe)

    def h(name: str, label: str, href: str = "") -> dict[str, str]:
        if name not in health:
            return _item(name, label, OFF, "?", href)
        ok, detail = health[name]
        return _item(
            name, label, OK if ok else BAD, "✓" if ok else "down", href,
            tip=f"{detail[:120]} (probed on 127.0.0.1)",
        )  # fmt: skip

    paused = await Limits.is_paused(db)
    items = [_item("hub", "hub", WARN if paused else OK, "paused" if paused else "✓")]
    items += [h("neo4j", "graph"), h("brain-indexer", "indexer")]
    # exposure: the watch posts #ops alerts; the last one decides (no alert yet = nothing known to be wrong)
    if not s.public_enabled:
        items.append(_item("exposure", "exposure", OFF, "off"))
    else:
        last = await db.fetchone(
            "SELECT json_extract(data,'$.alert') AS a FROM messages WHERE room_id='room-ops' AND kind='system'"
            " AND json_extract(data,'$.alert') IN ('public_exposure_failed','public_exposure_recovered') ORDER BY seq DESC LIMIT 1"
        )
        failing = bool(last and last["a"] == "public_exposure_failed")
        watch = getattr(app_state, "exposure_watch", None)
        last_ok = getattr(watch, "last_ok", "n/a")
        if failing or last_ok is False:
            items.append(_item("exposure", "exposure", BAD, "FAILING"))
        elif last_ok is None:
            items.append(_item("exposure", "exposure", WARN, "not checked yet"))
        else:
            items.append(_item("exposure", "exposure", OK, "\u2713"))
    slack = await _status_of(getattr(app_state, "slack_bridge", None))
    if slack is None:
        items.append(_item("slack", "slack", OFF, "off"))
    else:
        bad = slack.get("error") or slack.get("refused") or (slack.get("failures_24h") or 0) > 0
        items.append(_item("slack", "slack", WARN if bad else OK, "check" if bad else "✓"))
        ring = slack.get("ring")
        if ring is None:
            items.append(_item("ring", "ring", OFF, "off"))
        else:
            dead = ring.get("session") == "expired"
            items.append(_item("ring", "ring", BAD if dead else OK, "expired" if dead else "✓"))
    mail = await _status_of(getattr(app_state, "email_bridge", None))
    if mail is not None:
        items.append(
            _item(
                "email", "email", WARN if mail.get("error") or mail.get("failures_24h") else OK, "✓"
            )
        )
    mt = await cache.get("backup", SLOW_TTL_S, lambda: newest_backup(s.db_path))
    if mt is None:
        items.append(_item("backup", "backup", WARN, "none"))
    else:
        hrs = (time.time() - mt) / 3600
        items.append(
            _item(
                "backup",
                "backup",
                BAD if hrs > BACKUP_BAD_H else WARN if hrs > BACKUP_WARN_H else OK,
                f"{round(hrs)} h",
            )
        )
    try:
        items += _service_items(await service_rows(db, app_state))
    except Exception:  # ops not importable / unreadable files: the rest of the bar still renders
        pass
    if getattr(app_state, "fseventsd_big", False):  # only listed while it is too big
        items.append(_item("fseventsd", "macOS file events", WARN, "over 5 GB"))
    if agent_homes.stopped_at(s.librarian_dir):  # written by librarian.sh
        items.append(
            _item("librarian-start", "Brain librarian", WARN, "stopped at a startup question")
        )
    online = await db.fetchone(
        "SELECT COUNT(*) AS n FROM agents a JOIN presence p ON p.agent_id=a.id WHERE a.revoked_at IS NULL"
        " AND p.status IN ('idle','busy','blocked') AND (p.connected=1 OR p.heartbeat_at > ?)",
        (
            (datetime.now(UTC) - timedelta(seconds=120))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
        ),
    )
    items.append(_item("online", "online", OK, str(online["n"] if online else 0)))
    from hub.console import home

    # TASK-178: the badge counts what Home's Needs-you list shows (not the old inbox, which also counted unread DMs and notices)
    system = await home.system_panel(db, app_state, items)
    n_needs, pills = await home.top_pills(db, app_state, owner_id, system, datetime.now(UTC))
    unread = sum((await unread_for_him(db, owner_id)).values())
    board = getattr(app_state, "board", None)
    menu_six = await board_mode(db, s.board) == "on"  # the console's menu (base_console.html)
    trial = bool(menu_six and board and await collect.sorter_mode(db, board.collect) != "off")
    return {
        "menu_six": menu_six,
        "trial_tab": trial,
        "items": items, "needs": n_needs, "paused": paused, "unread": unread,
        "system": system, "pills": pills,
    }  # fmt: skip


async def online_agents(db: Database) -> list[dict[str, Any]]:
    from hub.agents import service as agents

    now_ = datetime.now(UTC)
    out = []
    for a in await agents.list_agents(db):
        if a["id"] == "ayman" or a["presence"]["status"] == "offline":
            continue
        out.append({
            "id": a["id"], "kind": a["kind"], "tier": a["trust_tier"],
            "device": a["machine"] or ("Slack" if a["id"] == "spectre" else a["kind"]),
            "status": a["presence"]["status"], "task": reveal(a["presence"]["task"]),
            "since": ago(a["presence"]["heartbeat_at"], now_),
        })  # fmt: skip
    return out


async def active_goals(db: Database, ctx: AuthContext) -> list[dict[str, Any]]:
    try:
        rows = await goals.list_goals(db, ctx, "active", 8)
    except Exception:  # a console without hub:goals/hub:read on its context still renders
        return []
    return [
        {
            "id": g["id"],
            "title": reveal(reveal(g["title"])),
            "done": g["progress"]["done"],
            "total": g["progress"]["total"],
        }
        for g in rows
    ]


async def ops_alerts(db: Database, limit: int = 10) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT body, created_at FROM messages WHERE room_id IN ('room-ops','dm:ayman:system') AND kind='system'"
        " AND COALESCE(json_extract(data,'$.alert'),'') != 'daily_digest' ORDER BY seq DESC LIMIT ?",
        (limit,),
    )
    return [
        {"text": trunc(r["body"]), "ago": ago(r["created_at"]), "at": r["created_at"]} for r in rows
    ]


async def overview(db: Database, app_state: Any, ctx: AuthContext) -> dict[str, Any]:
    from hub.dashboard.router import recent_messages

    return {
        "needs": await needs_you(db, app_state, ctx.agent_id),
        "online": await online_agents(db),
        "goals": await active_goals(db, ctx),
        "messages": (await recent_messages(db))[:10],
        "ops": await ops_alerts(db),
        "jarvis": await jarvis_tile(app_state),
    }


async def ack(db: Database, ctx: AuthContext, kind: str, ref: str) -> None:
    """Only the one contract kind, and only for a real #ops system message (no junk rows)."""
    from hub.rooms.errors import HubError

    if kind not in ACK_KINDS:
        raise HubError(422, f"kind must be one of {', '.join(ACK_KINDS)}")
    if not await db.fetchone(
        "SELECT 1 FROM messages WHERE id=? AND room_id IN ('room-ops','dm:ayman:system')", (ref,)
    ):
        raise HubError(404, "no such #ops message")
    await goals.ack(db, ctx, kind, ref)


# ---------------------------------------------------------------- Jarvis tile (TASK-109): read-only, files only
JARVIS_LABEL = "com.jarvis.l1wakeword"
JARVIS_FRESH_S = 15 * 60.0


def jarvis_files(home: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """What can be known WITHOUT asking launchd (no subprocess on a request path): is the LaunchAgent installed, how recent
    is the daemon's log, and what its last line says (mic missing / muted / listening). Only fixed words reach the page,
    never a path or a log line."""
    home = home or Path.home()
    plist = home / "Library" / "LaunchAgents" / f"{JARVIS_LABEL}.plist"
    out: dict[str, Any] = {
        "installed": plist.exists(),
        "state": "off",
        "text": "not installed",
        "detail": "",
    }
    if not out["installed"]:
        return out
    env_dir = ""
    try:  # a regex, not plistlib: this plist is not always well-formed XML and launchd still loads it
        m = re.search(r"<key>StandardOutPath</key>\s*<string>([^<]+)</string>", plist.read_text())
        env_dir = m.group(1) if m else ""
    except OSError:
        pass
    log = Path(env_dir) if env_dir else None
    if log is None or not log.is_file():
        return {
            **out,
            "state": "warn",
            "text": "no log",
            "detail": "installed; the daemon has not written a log",
        }
    age = (now if now is not None else time.time()) - log.stat().st_mtime
    try:
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 4096))
            tail = f.read().decode("utf-8", "replace").lower().strip().splitlines()[-6:]
    except OSError:
        tail = []
    last = " ".join(tail)
    if "waiting for the microphone" in last:
        word, state = "mic missing", "warn"
    elif tail and "muted" in tail[-1] and "unmuted" not in tail[-1]:
        word, state = "muted", "warn"
    elif age > JARVIS_FRESH_S:
        word, state = "quiet", "warn"
    else:
        word, state = "listening", "ok"
    return {
        "installed": True, "state": state, "text": word,
        "detail": f"log last written {int(age // 60)} min ago (read from its log; launchd not asked)",
    }  # fmt: skip


async def jarvis_tile(app_state: Any) -> dict[str, Any]:
    tile = await _cache(app_state).get("jarvis", 15.0, jarvis_files)
    return dict(tile)
