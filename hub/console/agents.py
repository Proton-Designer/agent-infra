"""Agents page read models (docs/70 §3 "Agents", CC-3): agents grouped by DEVICE, one card each, a detail drawer.

Read-only SQL with an explicit column allow-list: token hashes, the full wake configuration (it can name URLs or
Keychain items: only its `type` is shown), scopes of other agents' tokens and agent cards never reach a template.
Untrusted text (presence task, display name, message snippets, wake errors) is passed through but truncated here and
autoescaped by Jinja. The owner actions (revoke, rotate) live in hub/console/agents_router.py.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from hub.agents import passport as passports
from hub.agents import personas, services
from hub.agents import service as agents
from hub.agents.label import owner_label, plain, short_labels, shown_id
from hub.console.rooms_view import KIND_LABEL
from hub.console.service import ago
from hub.console.text import reveal
from hub.dashboard.router import _task_title
from hub.db.conn import Database
from hub.delivery import hook_presence, quota, signed_out, unread
from hub.machines import service as machines
from hub.messages import forward
from hub.oauth import families
from hub.oauth import identity as oauth_identity

SNIPPET = 160
TASK_TEXT = 80
CHANNELS_MAX = 8
ROOMS_MAX = 60
FULL_TASK = 500
QUALIFIER_RE = re.compile(r"^(.*\S)\s*\(([^()]*)\)$")
DRAWER_ROWS = 10
# Cloud agents with no sign-in left, whatever ended the last one, and the chat personas that speak through them. Read from the
# sign-ins themselves, never from the audit log (a test holds the query plan). An agent that also has a token of its own is not cut off.
_LATER = "expires_at > strftime('%Y-%m-%dT%H:%M:%fZ','now')"
CUT_OFF_SQL = (
    "WITH chains AS MATERIALIZED (SELECT agent_id,"
    f" MAX(used_at IS NULL AND revoked_at IS NULL AND {_LATER}) AS live FROM oauth_refresh GROUP BY agent_id),"
    " dead AS (SELECT agent_id FROM chains WHERE live=0"
    " EXCEPT SELECT agent_id FROM tokens WHERE audience IS NULL AND revoked_at IS NULL"
    f" AND (expires_at IS NULL OR {_LATER}))"
    # a persona that is being moved to an address of its own has two ways in: cut off only when both are gone
    " SELECT agent_id FROM dead WHERE agent_id NOT IN (SELECT agent_id FROM personas WHERE revoked_at IS NULL) UNION"
    " SELECT agent_id FROM personas WHERE revoked_at IS NULL AND door_id IN (SELECT agent_id FROM dead)"
    " AND agent_id NOT IN (SELECT agent_id FROM chains WHERE live=1)"
)
STATES = ("idle", "busy", "blocked", "away", "asleep", "offline")
CTX_KINDS = frozenset(
    {"claude_code", "subagent"}
)  # run hub_channel: they report their own context (TASK-194)
CLOUD_KINDS = frozenset(
    {"claude_app", "chatgpt", "gemini", "perplexity"}
)  # a chat app: no API exposes its context use to an MCP server
KIND_ICON = {  # name of the inline SVG symbol (console/_icons.html)
    "claude_code": "terminal", "subagent": "terminal", "sdk_worker": "gear", "claude_routine": "cloud",
    "claude_app": "chat", "chatgpt": "chat", "gemini": "chat", "perplexity": "chat", "spectre": "chat",
    "voice": "mic", "human": "person", "system": "gear",
}  # fmt: skip


def until(ts: str | None, now: datetime) -> str:
    """'in 80 d' / 'never' (a token without an expiry): never a raw ISO timestamp on a card."""
    if not ts:
        return "never"
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return "?"
    s = max(0, int((t - now).total_seconds()))
    return (
        f"in {s // 86400} d"
        if s >= 172800
        else f"in {round(s / 3600)} h"
        if s >= 5400
        else f"in {round(s / 60)} m"
    )


def trunc(s: Any, n: int) -> str:
    t = " ".join(str(s or "").split())
    return reveal(
        t if len(t) <= n else t[: n - 1] + "…"
    )  # hidden/bidi characters shown, never rendered


def device_of(a: dict[str, Any], names: dict[str, str]) -> str:
    """docs/70 §5: the machine for local agents, by the name it goes by (`names`: the machines that report); derived from
    tier/kind for public and external ones."""
    if a["trust_tier"] in ("public", "external") or a["id"] == "spectre":
        return (
            "Cloud"  # vendor apps and Spectre all run in someone's cloud, not on Ayman's machines
        )
    m = (a.get("machine") or "").lower()
    if m.startswith("mini") or "mac-mini" in m or "macmini" in m:
        return "Mac Mini"
    if "macbook" in m:
        return "MacBook"
    return names.get(m, "Other")


def _groups(names: dict[str, str]) -> list[str]:
    """The page's order: the two it began with, every other machine that reports, then what runs elsewhere."""
    more = [device_of({"trust_tier": "local", "id": "", "machine": h}, names) for h in names]
    return list(dict.fromkeys(["Mac Mini", "MacBook", *more, "Cloud", "Other"]))


def is_plumbing(agent_id: str) -> bool:
    """A background service (hub/agents/services.py): a program with a hub identity, not an AI agent."""
    return services.is_service(agent_id)


def split_name(name: str, team: str = "") -> tuple[str, str]:
    """("Engineer 1", "Agent Hub") for the card. A member of a team shows its team in place of any trailing "(...)"; otherwise
    the "(...)" itself is shown muted. The full name stays in the title and the popup."""
    m = QUALIFIER_RE.match(name)
    return (m.group(1) if m else name), (team or (m.group(2) if m else ""))


TEAM_FLAGS = {"paused": "team paused", "stopped": "team stopped", "failed": "team failed"}
WAKE_FAIL_FRESH_S = 86400  # an old failure must not mark a card for ever


def flags_of(
    *,
    expired: bool,
    token: bool,
    identity_lost: bool,
    team_status: str,
    wake: Any,
    wake_age_s: float | None,
    blocked: bool = False,
    evidence: dict[str, Any] | None = None,
    holding: int = 0,
    disconnected: str = "",
    not_reading: tuple[int, int] | None = None,  # UNREAD-ALARM: (unread, minutes)
    signed_out: bool = False,
) -> list[dict[str, str]]:
    """What is NOT normal about an agent, worst first (TASK-212b): shown on the card's status line, not only in Details."""
    out = []
    if expired:
        out.append(("expired", "bad", "The identity has expired: it can no longer connect"))
    elif (
        disconnected
    ):  # OAUTH-REFRESH-LOST-RESPONSE: its sign-in is dead until Ayman connects it again
        tip = "It has no sign-in left: connect it again from that app"
        out.append((f"Disconnected: reconnect in {disconnected}", "bad", tip))
    elif not token:
        out.append(("no token", "bad", "No live token (revoked or expired): it cannot connect"))
    if signed_out:
        tip = "Its Claude login ended: sign in again under Settings, System, Claude accounts"
        out.append(("signed out", "bad", tip))
    if identity_lost:
        out.append(("needs attention", "bad", "Running without its hub identity"))
    if evidence and evidence["state"] == "blocked_permission" and not evidence["stale"]:  # TASK-232
        since = hook_presence.local_hhmm(evidence["since"])
        out.append(
            (
                f"waits on a permission prompt since {since}",
                "warn",
                "Someone must answer it in its terminal",
            )
        )
    elif evidence and evidence["stale"]:
        out.append(("no recent signal", "warn", "Its last report is too old to be believed"))
    if not_reading:
        n, mins = not_reading
        tip = "Messages sent to it are waiting unread"
        out.append((f"Not reading: {n} unread for {mins} min", "bad", tip))
    if holding:  # TASK-237
        out.append(
            (f"holding {holding}", "warn", "New requests wait until its 5-hour window resets")
        )
    if blocked:
        out.append(
            ("blocked in a long command", "warn", "Messages are waiting while one command runs")
        )
    if team_status in TEAM_FLAGS:
        out.append(
            (TEAM_FLAGS[team_status], "bad" if team_status == "failed" else "warn", "Its team")
        )
    if wake is not None and not wake and wake_age_s is not None and wake_age_s < WAKE_FAIL_FRESH_S:
        out.append(("wake failed", "warn", "The last attempt to wake it failed"))
    return [{"label": a, "level": b, "tip": c} for a, b, c in out]


# AGENTS-FOLD: stuck, or off when it should not be. A closed machine group is tinted for these (not a paused team or a lapsed token).
STUCK_FLAGS = (
    "signed out",
    "needs attention",
    "waits on a permission prompt",
    "blocked in a long command",
    "team failed",
    "wake failed",
)


def needs_attention(card: dict[str, Any]) -> bool:
    return card["status"] == "blocked" or any(
        f["label"].startswith(STUCK_FLAGS) for f in card["flags"]
    )


def _woke(row: dict[str, Any]) -> bool:
    """False only for a ring that failed: one put off because the agent is busy is not a failure."""
    from ops.services import DEFERRED_WAKE

    return bool(row["ok"]) or row["error"] in DEFERRED_WAKE


def _age_s(ts: str | None, now: datetime) -> float | None:
    try:
        return (
            (now - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds()
            if ts
            else None
        )
    except ValueError:
        return None


async def memberships(db: Database) -> dict[str, Any]:
    """agent id -> its team row (name, role, who it reports to, model): current members of teams that are not archived."""
    return {
        r["agent_id"]: r
        for r in await db.fetchall(
            "SELECT m.agent_id, m.team_id, t.name AS team, t.status AS team_status, m.role_title, m.parent_agent_id, m.model FROM team_members m"
            " JOIN teams t ON t.id = m.team_id WHERE m.removed_at IS NULL AND t.status <> 'archived'"
        )
    }


def _wake_type(raw: str | None) -> str | None:
    try:
        d = json.loads(raw) if raw else None
    except ValueError:
        return None
    t = d.get("type") if isinstance(d, dict) else None
    return t if isinstance(t, str) and t.isidentifier() and len(t) <= 32 else None


async def _by_agent(db: Database, sql: str, params: tuple = ()) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for r in await db.fetchall(sql, params):
        out.setdefault(r["agent_id"], []).append(r)
    return out


async def agent_cards(
    db: Database, now: datetime | None = None, *, keep_services: bool = False
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    rows = await agents.list_agents(db)
    wake_raw = {
        r["id"]: r["wake"]
        for r in await db.fetchall("SELECT id, wake FROM agents WHERE revoked_at IS NULL")
    }
    tokens = await _by_agent(
        db,
        "SELECT agent_id, MIN(created_at) AS first, MAX(created_at) AS newest, MAX(last_used_at) AS used,"
        " MIN(expires_at) AS expires, COUNT(*) AS n FROM tokens WHERE revoked_at IS NULL"
        " AND (expires_at IS NULL OR expires_at > ?) GROUP BY agent_id",
        (now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),),
    )
    wakes = await _by_agent(
        db,
        "SELECT w.agent_id, w.type, w.ok, w.at, w.error FROM wake_log w WHERE w.at = ("
        " SELECT MAX(at) FROM wake_log x WHERE x.agent_id = w.agent_id AND x.type != 'suppressed') AND w.type != 'suppressed'",
    )
    chans = await _by_agent(
        db,
        "SELECT m.agent_id, COALESCE(r.name, r.id) AS name, r.kind FROM members m JOIN rooms r ON r.id = m.room_id"
        " WHERE r.archived_at IS NULL AND r.kind <> 'dm' ORDER BY r.name",
    )
    tasks = await _by_agent(
        db,
        "SELECT t.assignee_id AS agent_id, t.state, m.body, m.data FROM tasks t JOIN messages m ON m.id = t.message_id"
        " WHERE t.assignee_id IS NOT NULL AND t.state IN ('working','input_required')"
        " ORDER BY t.updated_at DESC",
    )
    from hub.agents import ctx as agent_ctx

    own_ctx = await agent_ctx.self_reports(db)
    teams = await memberships(db)
    sup_ctx = {
        r["agent_id"]: dict(r)
        for r in await db.fetchall(
            "SELECT agent_id, ctx_pct, reported_at FROM team_member_state WHERE ctx_pct IS NOT NULL ORDER BY reported_at"
        )
    }
    lost = {  # the supervisor's own verdict, as on the team pages (TASK-204)
        r["agent_id"]
        for r in await db.fetchall(
            "SELECT agent_id FROM team_member_state WHERE identity = 'lost' AND state <> 'down'"
        )
    }
    blocked = {  # TASK-214: the supervisor's report, kept only while the state is not down
        r["agent_id"]
        for r in await db.fetchall(
            "SELECT agent_id FROM team_member_state WHERE blocked_since IS NOT NULL AND state <> 'down'"
        )
    }
    renewable = {  # a cloud connector's access token lasts an hour: a live refresh token means it can still connect
        r["agent_id"]
        for r in await db.fetchall(
            "SELECT agent_id FROM oauth_refresh WHERE used_at IS NULL AND revoked_at IS NULL AND expires_at > ?",
            (now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),),
        )
    }
    cut_off = {  # a cloud connector with no sign-in left, and its personas
        r["agent_id"] for r in await db.fetchall(CUT_OFF_SQL)
    }
    out_now = await signed_out.marked(db, now.timestamp())  # SIGNED-OUT-HOLD
    five_hour = await quota.current(db, now)  # TASK-237: empty unless quota-aware delivery is on
    held = await quota.holding(db)
    silent = await unread.outages(db)
    probed = await unread.probes(db)
    notes = await forward.notes(db)
    names = await machines.names(db)
    devices: dict[str, dict[str, Any]] = {
        d: {"name": d, "agents": [], "sessions": [], "services": [], "node": None}
        for d in _groups(names)
    }
    for a in rows:
        aid = a["id"]
        tk = (tokens.get(aid) or [None])[0]
        w = (wakes.get(aid) or [None])[0]
        task = (tasks.get(aid) or [None])[0]
        # "seen" is the latest sign of life: a heartbeat, a stream, or just a token being used
        seen_at = max(
            (x for x in (a["presence"]["heartbeat_at"], tk["used"] if tk else None) if x),
            default=None,
        )
        given = " ".join(str(a.get("display_name") or aid).split())
        name = plain(given, 40) or aid
        # split "Role (Team)" BEFORE the brackets are removed, then clean each part (TASK-241b)
        head, tail = split_name(given)
        short = plain(head, 40) or aid
        team = trunc((teams[aid]["team"] if aid in teams else ""), 40)
        qualifier = team or plain(tail, 40)
        card = {
            "id": aid,
            "name": name,
            "vid": shown_id(aid, name),  # TASK-241b: the verified id, printed under any other name
            "short": short,
            "qualifier": qualifier,
            "kind": a["kind"],
            "icon": KIND_ICON.get(a["kind"], "gear"),
            "tier": a["trust_tier"],
            "lifecycle": a["lifecycle"],
            "status": a["presence"]["status"] if a["presence"]["status"] in STATES else "offline",
            "reach": a["presence"].get("reach"),
            "how": a["presence"].get("reach_note") or a["presence"].get("reachability") or "",
            "task": trunc(a["presence"]["task"], TASK_TEXT),
            "task_full": trunc(a["presence"]["task"], FULL_TASK),
            "linked_task": (
                {"state": task["state"], "title": trunc(_task_title(task["body"], task["data"]), TASK_TEXT)}
                if task
                else None
            ),
            "pp": await passports.passport(db, aid),
            "seen": ago(seen_at, now),
            "seen_at": seen_at,
            "wake": _wake_type(wake_raw.get(aid))
            or (
                "push (channel)"
                if a["presence"].get("connection_kind") == "channel"
                and a["presence"]["status"] != "offline"
                else "none"
            ),
            "wake_last": (
                {"ok": bool(w["ok"]), "type": trunc(w["type"], 20), "ago": ago(w["at"], now), "error": trunc(w["error"], 60)}
                if w
                else None
            ),
            "channels": [trunc(c["name"], 30) for c in (chans.get(aid) or [])][:CHANNELS_MAX],
            "channels_more": max(0, len(chans.get(aid) or []) - CHANNELS_MAX),
            "rooms": [trunc(c["name"], 40) for c in (chans.get(aid) or [])][:ROOMS_MAX],
            "token": (
                {"age": ago(tk["first"], now), "used": ago(tk["used"], now), "expires": until(tk["expires"], now), "n": tk["n"]}
                if tk
                else None
            ),
            "ctx": (
                agent_ctx.choose(
                    (sup_ctx.get(aid) or {}).get("ctx_pct"), (sup_ctx.get(aid) or {}).get("reported_at"), own_ctx.get(aid), now
                )
                if a["kind"] in CTX_KINDS
                else agent_ctx.choose(None, None, own_ctx.get(aid), now, reports=False)
                if a["kind"] in CLOUD_KINDS
                else None
            ),
            "plumbing": is_plumbing(aid),
            "protected": aid in agents.PROTECTED_IDS,
            "machine": a.get("machine") or "",
            "five_hour": round(five_hour[aid]) if aid in five_hour else None,
        }  # fmt: skip
        if aid in probed and probed[aid]["seq"] is not None:  # shadow asked nothing: say nothing
            card["probe"] = {
                "at": hook_presence.local_hhmm(probed[aid]["at"]),
                "ok": probed[aid]["ok"],
            }
        if aid in cut_off:  # never shown as here: it cannot reach the hub
            card["status"], card["reach"] = "offline", None
        card["flags"] = flags_of(
            disconnected=families.vendor(a["kind"])[0] if aid in cut_off else "",
            expired=(card["pp"] or {}).get("state") == "expired",
            token=tk is not None or aid in renewable,
            identity_lost=aid in lost and aid in teams,
            team_status=teams[aid]["team_status"] if aid in teams else "",
            wake=_woke(w) if w else None,
            wake_age_s=_age_s(w["at"], now) if w else None,
            blocked=aid in blocked and aid in teams,
            signed_out=aid in out_now,
            evidence=a["presence"].get("evidence"),
            holding=held.get(aid, 0),
            not_reading=(
                silent[aid]["n"],
                int((_age_s(silent[aid]["since"], now) or 0) // 60),
            )
            if silent.get(aid, {}).get("n")
            else None,
        )
        card["note"] = notes.get(aid, "")
        dev = devices[device_of(a, names)]
        if card["plumbing"]:
            dev["services"].append(card)
        else:
            (dev["sessions"] if a["lifecycle"] != "permanent" else dev["agents"]).append(card)
    # device card: the hub-node daemon (agent node-<machine>) and the live session count
    for d in devices.values():
        for c in d["services"]:
            if c["id"].startswith("node-"):
                d["node"] = {"id": c["id"], "status": c["status"], "seen": c["seen"]}
        for k in (
            "agents",
            "sessions",
        ):  # SEND-ONLY-FORWARD: who reads comes first, so a search does too
            d[k].sort(key=lambda c: bool(c["note"]))
        d["online_sessions"] = sum(
            1 for c in d["sessions"] if c["status"] not in ("offline", "asleep")
        )
        everyone = (
            d["agents"] + d["sessions"]
        )  # one count: a session is an agent that is here for a while
        d["total"] = len(everyone)
        d["online"] = sum(1 for c in everyone if c["status"] not in ("offline", "asleep"))
        d["busy"] = sum(1 for c in everyone if c["status"] == "busy")
        d["attention"] = sum(1 for c in d["agents"] + d["sessions"] if needs_attention(c))
    shown = [d for d in devices.values() if d["agents"] or d["sessions"] or d["services"]]
    total = sum(len(d["agents"]) + len(d["sessions"]) for d in shown)
    online = sum(
        1
        for d in shown
        for c in d["agents"] + d["sessions"]
        if c["status"] not in ("offline", "asleep")
    )
    if not keep_services:  # services are listed on the Security page, not with the agents
        shown = [d for d in shown if d["agents"] or d["sessions"]]
    return {"devices": shown, "total": total, "online": online}


async def service_rows(db: Database, now: datetime | None = None) -> list[dict[str, Any]]:
    """Background services (programs, not AI agents) for the Security page: status, token age, what each does."""
    cards = await agent_cards(db, now, keep_services=True)
    return [
        {**c, "device": d["name"], "about": services.about(c["id"])}
        for d in cards["devices"]
        for c in d["services"]
    ]


def _card_of(cards: dict[str, Any], agent_id: str) -> dict[str, Any] | None:
    return next(
        (
            c
            for d in cards["devices"]
            for k in ("agents", "sessions", "services")
            for c in d[k]
            if c["id"] == agent_id
        ),
        None,
    )


def _head(
    a: dict[str, Any], card: dict[str, Any] | None, team: str, names: dict[str, str]
) -> dict[str, Any]:
    """The drawer's header: the name, then the id (always: a name is self-chosen), what it is and where it runs."""
    device = device_of(a, names)
    line = [a["id"], KIND_LABEL.get(a["kind"]) or a["kind"].replace("_", " ")]
    return {
        "name": short_labels({a["id"]: (a.get("display_name"), [team] if team else [])})[a["id"]],
        "line": line + ([] if device == "Other" else [device]),
        "status": (card or {}).get("status", ""),
        "state": ((card or {}).get("status") == "offline" and (card or {}).get("reach"))
        or (card or {}).get("status", ""),
    }


async def header(db: Database, agent_id: str, now: datetime | None = None) -> dict[str, Any] | None:
    """The same header for the drawer's other tab."""
    a = await agents.get_agent(db, agent_id)
    if a is None:
        return None
    cards = await agent_cards(db, now or datetime.now(UTC), keep_services=True)
    mine = (await memberships(db)).get(agent_id)
    team = mine["team"] if mine else ""
    return _head(a, _card_of(cards, agent_id), team, await machines.names(db))


async def drawer(db: Database, agent_id: str, now: datetime | None = None) -> dict[str, Any] | None:
    """Recent traffic, wake log and audit of one agent (owner-only; every page view of it is audited by the router)."""
    now = now or datetime.now(UTC)
    a = await agents.get_agent(db, agent_id)
    if a is None:
        return None
    sent = await db.fetchall(
        "SELECT m.seq, m.created_at, COALESCE(r.name, r.id) AS room, m.body FROM messages m JOIN rooms r ON r.id = m.room_id"
        " WHERE m.sender_id = ? ORDER BY m.seq DESC LIMIT ?",
        (agent_id, DRAWER_ROWS),
    )
    got = await db.fetchall(
        "SELECT m.seq, m.created_at, COALESCE(r.name, r.id) AS room, m.sender_id AS who, m.body FROM messages m"
        " JOIN rooms r ON r.id = m.room_id JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = ?"
        " WHERE m.sender_id <> ? AND (r.kind = 'dm' OR m.mentions LIKE ?) ORDER BY m.seq DESC LIMIT ?",
        (agent_id, agent_id, f'%"{agent_id}"%', DRAWER_ROWS),
    )
    wake = await db.fetchall(
        "SELECT type, ok, at, error, reason FROM wake_log WHERE agent_id = ? ORDER BY at DESC LIMIT ?",
        (agent_id, DRAWER_ROWS),
    )
    aud = await db.fetchall(
        "SELECT action, target, at FROM audit_log WHERE agent_id = ? OR target = ? ORDER BY at DESC LIMIT ?",
        (agent_id, agent_id, DRAWER_ROWS),
    )
    cards = await agent_cards(db, now, keep_services=True)
    card = _card_of(cards, agent_id)
    teams = await memberships(db)
    names = await machines.names(db)
    head = _head(a, card, teams[agent_id]["team"] if agent_id in teams else "", names)
    team = None
    if agent_id in teams:
        t = teams[agent_id]
        boss = t["parent_agent_id"]
        boss_row = await agents.get_agent(db, boss) if boss else None
        team = {
            "id": t["team_id"],
            "name": trunc(t["team"], 40),
            "role": trunc(t["role_title"], 60),
            "reports_to": owner_label(boss, (boss_row or {}).get("display_name")) if boss else "",
            "model": trunc(t["model"], 30),
        }
    return {
        "id": agent_id,
        "card": card,
        "team": team,
        "device": device_of(a, names),
        "head": head,
        "via": (await oauth_identity.labels(db)).get(agent_id),  # TASK-222
        "pp": await passports.passport(db, agent_id),
        "name": head["name"],
        "kind": a["kind"],
        "tier": a["trust_tier"],
        "lifecycle": a["lifecycle"],
        "protected": agent_id in agents.PROTECTED_IDS,
        "persona_of": (await personas.labels(db)).get(agent_id),  # PERSONA-TOKEN: no Rotate button for a persona
        "sent": [{"ago": ago(r["created_at"], now), "at": r["created_at"], "room": trunc(r["room"], 30), "text": trunc(r["body"], SNIPPET)} for r in sent],
        "received": [{"ago": ago(r["created_at"], now), "at": r["created_at"], "room": trunc(r["room"], 30), "who": r["who"], "text": trunc(r["body"], SNIPPET)} for r in got],
        "wake_log": [{"ago": ago(r["at"], now), "type": trunc(r["type"], 20), "ok": bool(r["ok"]), "error": trunc(r["error"], 60),
                     "why": trunc(r["reason"], 90) if r["type"] == "suppressed" else ""} for r in wake],
        "audit": [{"ago": ago(r["at"], now), "action": trunc(r["action"], 40), "target": trunc(r["target"], 40)} for r in aud],
    }  # fmt: skip


# What stops working when a PLUMBING identity (a service/device token, not an agent Ayman talks to) is revoked or rotated.
# Shown in the confirm panel (TASK-065). Matching is by id; None for an ordinary agent.
_PLUMBING: tuple[tuple[str, str, str], ...] = (
    ("brain-svc", "brain-mcp can no longer check hub tokens: every Brain tool call from every agent fails",
     "brain-mcp keeps failing token checks until its secrets/brain_service_token holds the new token and it is restarted"),
    ("console-brain", "the console's Brain page goes blank (it reads the graph through this token)",
     "the Brain page stays blank until secrets/console_brain_token holds the new token and the hub is restarted"),
    ("selftest", "the daily self-test cannot post its summary to #ops",
     "the self-test cannot post until the Keychain item agent-hub-selftest holds the new token"),
    ("mini-worker", "the #work-queue worker stops: new tasks wait unclaimed",
     "the worker is rejected until the Keychain item agent-hub-worker holds the new token and it restarts"),
    ("launcher-", "that device's launcher cannot open Claude Code sessions: wakes for new sessions there stop",
     "the launcher is rejected until its token file on that device is replaced and it restarts"),
    ("node-", "that device's hub-node can no longer register or wake sessions: remote wakes there stop",
     "the hub-node is rejected until its token on that device is replaced and it restarts"),
    ("hub-node", "that device's hub-node can no longer register or wake sessions: remote wakes there stop",
     "the hub-node is rejected until its token on that device is replaced and it restarts"),
)  # fmt: skip


def plumbing_effect(agent_id: str, action: str) -> str | None:
    for prefix, revoked, rotated in _PLUMBING:
        if (
            agent_id == prefix
            or (prefix.endswith("-") and agent_id.startswith(prefix))
            or (prefix == "hub-node" and agent_id.startswith("hub-node"))
        ):
            return revoked if action == "revoke" else rotated
    return None
