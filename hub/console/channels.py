"""Channels page (docs/70-control-center.md §3): rooms + DMs, the bridges panel, one room with a live feed and
post-as-Ayman. Read models only; posting goes through the normal message service, so every limit, the hop
breaker and the audit apply exactly as for any sender."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.agents import services
from hub.console.service import ago
from hub.console.text import reveal
from hub.db.conn import Database
from hub.messages import reactions
from hub.messages.envelope import ENVELOPE_SELECT

FEED_LIMIT = 50


def _hour_ago() -> str:
    return (
        (datetime.now(UTC) - timedelta(hours=1))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


async def rooms_list(db: Database, owner_id: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT r.id, r.name, r.kind,"
        " (SELECT COUNT(*) FROM members m JOIN agents a ON a.id = m.agent_id WHERE m.room_id = r.id AND a.revoked_at IS NULL) AS members,"
        " (SELECT MAX(created_at) FROM messages x WHERE x.room_id = r.id) AS last_activity,"
        " (SELECT COUNT(*) FROM messages x WHERE x.room_id = r.id AND x.created_at > ?) AS last_hour,"
        " (SELECT last_read_seq FROM members o WHERE o.room_id = r.id AND o.agent_id = ?) AS my_read"
        " FROM rooms r WHERE r.archived_at IS NULL ORDER BY last_activity DESC, r.name",
        (_hour_ago(), owner_id),
    )
    out = []
    for r in rows:
        unread = None
        if r["my_read"] is not None:
            u = await db.fetchone(
                "SELECT COUNT(*) AS n FROM messages WHERE room_id=? AND seq > ? AND sender_id != ? AND "
                + services.not_automatic("sender_id"),
                (r["id"], r["my_read"], owner_id),
            )
            unread = u["n"] if u else 0
        label = r["name"]
        if not label:  # a DM: show who is in it
            ms = await db.fetchall(
                "SELECT agent_id FROM members WHERE room_id=? ORDER BY agent_id", (r["id"],)
            )
            label = " ↔ ".join(m["agent_id"] for m in ms) or r["id"]
        out.append({
            "id": r["id"], "label": label, "kind": r["kind"], "members": r["members"],
            "last": ago(r["last_activity"]) if r["last_activity"] else "never",
            "unread": unread, "rate": r["last_hour"],
        })  # fmt: skip
    return out


def _flag(v: Any) -> str:
    return "yes" if v else "no"


def _row(label: str, value: Any) -> tuple[str, str]:
    return label, "never" if value is None else str(value)


def _p(
    name: str,
    state: str,
    pill: str,
    summary: str,
    rows: list[tuple[str, str]] | None = None,
    href: str = "",
) -> dict[str, Any]:
    """One compact bridge row (TASK-190): name, a status pill (state = ok | warn | bad | off), ONE line, an action link, and the
    full status rows behind a Details disclosure."""
    return {
        "name": name,
        "state": state,
        "pill": pill,
        "summary": summary,
        "rows": rows or [],
        "href": href,
    }


def _line(*parts: str) -> str:
    return " · ".join(x for x in parts if x)


def bridge_panels(
    app_state: Any, statuses: dict[str, dict[str, Any] | None]
) -> list[dict[str, Any]]:
    """Display rows from the bridges' status() dicts (already secret-free); absent = 'off'."""
    panels: list[dict[str, Any]] = []
    s = statuses.get("slack")
    if s is None:
        panels.append(
            _p("Slack bridge", "off", "off", "Not enabled in this hub.", href="/dashboard/setup")
        )
    else:
        bad = bool(s.get("error") or s.get("refused") or s.get("failures_24h"))
        errs = s.get("failures_24h")
        panels.append(_p(
            "Slack bridge", "warn" if bad else "ok", "needs a look" if bad else "on",
            _line(
                f"channel {s['channel']}" if s.get("channel") else "",
                f"last in {ago(s['last_in'])}" if s.get("last_in") else "no messages in yet",
                f"{errs} errors in 24 h" if errs else "",
            ),
            [
                _row("channel", s.get("channel")), _row("peer configured", _flag(s.get("peer_configured"))),
                _row("last in", ago(s["last_in"]) if s.get("last_in") else None),
                _row("last out", ago(s["last_out"]) if s.get("last_out") else None),
                _row("queue depth", s.get("queue_depth")),
                _row("errors (24 h)", s.get("failures_24h")),
                _row("send / poll failures", f"{s.get('send_failures', 0)} / {s.get('poll_failures', 0)}"),
            ],
        ))  # fmt: skip
        ring = s.get("ring")
        if ring is None:
            panels.append(
                _p(
                    "Spectre ring",
                    "off",
                    "off",
                    "Not enabled in this hub.",
                    href="/dashboard/setup",
                )
            )
        else:
            dead = ring.get("session") == "expired"
            panels.append(_p(
                "Spectre ring", "bad" if dead else "ok", "sign-in expired" if dead else "on",
                _line(
                    f"session {ring.get('session', '?')}",
                    f"last ring {ago(ring['last_ring'])}" if ring.get("last_ring") else "never rung",
                    f"rings today {ring.get('rings_today', 0)} / {ring.get('daily_cap', '?')}",
                    "held" if ring.get("held") else "",
                ),
                [
                    ("enabled", "yes"), ("session", ring.get("session", "?")),
                    _row("last ring", ago(ring["last_ring"]) if ring.get("last_ring") else None),
                    ("rings today", f"{ring.get('rings_today', 0)} / {ring.get('daily_cap', '?')}"),
                    ("held", _flag(ring.get("held"))),
                ],
                "/dashboard/setup" if dead else "",
            ))  # fmt: skip
    m = statuses.get("email")
    if m is None:
        panels.append(
            _p("Email bridge", "off", "off", "Not enabled in this hub.", href="/dashboard/setup")
        )
    else:
        bad = bool(m.get("error") or m.get("failures_24h"))
        panels.append(_p(
            "Email bridge", "warn" if bad else "ok", "needs a look" if bad else "on",
            _line(
                f"last in {ago(m['last_in'])}" if m.get("last_in") else "no mail in yet",
                f"{m.get('awaiting_reply')} awaiting reply" if m.get("awaiting_reply") else "",
                f"{m.get('failures_24h')} errors in 24 h" if m.get("failures_24h") else "",
            ),
            [
                _row("last in", ago(m["last_in"]) if m.get("last_in") else None),
                _row("last out", ago(m["last_out"]) if m.get("last_out") else None),
                _row("queue depth", m.get("queue_depth")), _row("awaiting reply", m.get("awaiting_reply")),
                _row("errors (24 h)", m.get("failures_24h")),
            ],
        ))  # fmt: skip
    panels.append(
        _p(
            "ntfy",
            "off",
            "not configured",
            "Push notifications are not set up in this hub.",
            href="/dashboard/setup",
        )
    )
    return panels


async def mark_room_read(db: Database, room_id: str, viewer: str, up_to_seq: int) -> None:
    """Advance the viewer's read cursor for this room (never backwards): the same rule as the MCP read path
    (hub.mcp.tools._mark_read): per room, up to the newest message actually shown."""
    async with db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq = MAX(last_read_seq, ?) WHERE agent_id=? AND room_id=?",
            (up_to_seq, viewer, room_id),
        )


async def stretch(
    db: Database, room_id: str, before: int = 0, after: int = 0, limit: int = FEED_LIMIT
) -> dict[str, Any]:
    """A stretch of one conversation, oldest first: the newest messages, those before a number, or those after one; and whether
    there is more on either side. A reply names what it answers, also when that message lies outside the stretch."""
    from hub.dashboard.router import _short

    if after:
        rows = await db.fetchall(
            ENVELOPE_SELECT + " WHERE m.room_id=? AND m.seq > ? ORDER BY m.seq LIMIT ?",
            (room_id, after, limit),
        )
    else:
        rows = await db.fetchall(
            ENVELOPE_SELECT + " WHERE m.room_id=? AND m.seq < ? ORDER BY m.seq DESC LIMIT ?",
            (room_id, before or 2**62, limit),
        )
        rows = list(reversed(rows))
    shown = await reactions.attach(db, [_short(r) for r in rows])
    known = {m["id"]: (m["from"], m["content"]) for m in shown}
    roots = {m["thread_root"] for m in shown if m.get("thread_root")} - set(known)
    if roots:
        for r in await db.fetchall(
            f"SELECT id, sender_id, body FROM messages WHERE room_id=? AND id IN ({','.join('?' * len(roots))})",
            (room_id, *roots),
        ):
            known[r["id"]] = (r["sender_id"], str(reveal(r["body"])))
    for m in shown:
        root = known.get(m["thread_root"]) if m.get("thread_root") else None
        m["reply_to"] = {"from": root[0], "snippet": root[1][:90]} if root else None

    async def more(side: str, seq: int) -> bool:
        return bool(
            await db.fetchone(
                f"SELECT 1 FROM messages WHERE room_id=? AND seq {side} ? LIMIT 1", (room_id, seq)
            )
        )

    return {
        "messages": shown,
        "older": bool(shown) and await more("<", shown[0]["seq"]),
        "newer": bool(shown) and await more(">", shown[-1]["seq"]),
    }


async def around(db: Database, room_id: str, message_id: str) -> dict[str, Any] | None:
    """The stretch a found message stands in. None: no such message in this room."""
    m = await db.fetchone(
        "SELECT seq FROM messages WHERE id=? AND room_id=?", (message_id, room_id)
    )
    if m is None:
        return None
    first = await db.fetchone(
        "SELECT MIN(seq) AS s FROM (SELECT seq FROM messages WHERE room_id=? AND seq <= ? ORDER BY seq DESC LIMIT 16)",
        (room_id, m["seq"]),
    )
    got = await stretch(db, room_id, after=(first["s"] if first else m["seq"]) - 1)
    return got if got["newer"] else await stretch(db, room_id)  # near the end: simply the newest


async def room_detail(
    db: Database, room_id: str, viewer: str = "ayman", at: str = ""
) -> dict[str, Any] | None:

    room = await db.fetchone("SELECT id, name, kind, topic FROM rooms WHERE id=?", (room_id,))
    if room is None:
        return None
    members = await db.fetchall(
        "SELECT m.agent_id, m.role, a.trust_tier, a.kind FROM members m JOIN agents a ON a.id=m.agent_id"
        " WHERE m.room_id=? AND a.revoked_at IS NULL"
        " AND (a.expires_at IS NULL OR a.expires_at > strftime('%Y-%m-%dT%H:%M:%fZ','now')) ORDER BY m.agent_id",
        (room_id,),
    )
    part = (await around(db, room_id, at) if at else None) or await stretch(db, room_id)
    seen = await db.fetchone(
        "SELECT last_read_seq FROM members WHERE room_id=? AND agent_id=?", (room_id, viewer)
    )
    news = [
        m
        for m in part["messages"]
        if seen and m["seq"] > seen["last_read_seq"] and m["from"] != viewer
    ]
    member_ids = {m["agent_id"] for m in members}
    from hub.agents.alias import aliases_of

    names = await aliases_of(
        db
    )  # {agent id: [alias, ...]}: `@duet` mentions the agent it names (TASK-170)
    mentionable = [
        {"id": m["agent_id"], "names": [m["agent_id"], *names.get(m["agent_id"], [])]}
        for m in members
        if m["agent_id"] != viewer
    ]
    invitable = [
        r["id"]
        for r in await db.fetchall(
            "SELECT id FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('system','human') AND id != 'ayman'"
            " ORDER BY id LIMIT 200"
        )
        if r["id"] not in member_ids
    ]
    return {
        "id": room["id"], "name": room["name"] or room["id"], "kind": room["kind"], "topic": room["topic"],
        "members": [dict(m) for m in members],
        "i_am_member": any(m["agent_id"] == viewer for m in members),
        "messages": part["messages"], "older": part["older"], "newer": part["newer"],
        "at": at if any(m["id"] == at for m in part["messages"]) else "",
        "first_new": news[0]["id"] if news else "", "invitable": invitable, "mentionable": mentionable,
    }  # fmt: skip
