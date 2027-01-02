"""The console's "Rooms and DMs" list (TASK-130): structured, human-first. Read model only.

Sections, in order: Agents (agents-direct, spectre-desk, other channels, and the owner's DMs with live agents) · System (the feeds:
#ops, #work-queue, ...) · Agent-to-agent DMs (the owner is not in them) · Archive (collapsed). A room lands in the Archive by rule
(a member is revoked or expired, a member is a test agent, nothing said for 7 days) or because the owner archived it; the owner can
always pull one back out (`console_state`). Nothing is ever deleted. Names are what a person reads: an alias or display name,
never `oauth-claude-ai-cb7f`."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.agents import alias as alias_mod
from hub.agents import services
from hub.agents.label import owner_label, plain
from hub.console import pins as pins_mod
from hub.console.service import ago
from hub.console.text import reveal, unmarked
from hub.db.conn import Database
from hub.db.util import now as now_iso
from hub.messages import forward

QUIET_DAYS = 7  # the default of the retention setting (hub.console.retention.Cfg.archive_days)
SEARCH_MEMBERS_MAX = 8
# agents that exist only for tests / probes: any room they are in is clutter (automatic Archive)
# (TASK-192: + the one-off build notes/ci notes posters of the manual red-team runs, cc-mini-rt-* sessions and zz-* scratch identities)
TEST_AGENT = re.compile(
    r"^(redteam|rt-.*|val-.*|.*-peer-test|jarvis-e2e-.*|oauth-oauth-smoke.*|selftest.*|build-notes|ci-notes|cc-mini-rt-.*|zz-.*)$"
)
# the feeds, in the order a person wants them
SYSTEM_ORDER = (
    "#ops",
    "#work-queue",
    "#brain-updates",
    "#brain-inbox",
    "#general",
    "#announcements",
)
KIND_LABEL = {
    "claude_app": "Claude app",
    "claude_code": "Claude Code",
    "claude_routine": "Routine",
    "subagent": "Sub-agent",
    "sdk_worker": "Worker",
    "spectre": "Slack bridge",
    "chatgpt": "ChatGPT",
    "gemini": "Gemini",
    "perplexity": "Perplexity",
    "voice": "Voice",
    "human": "You",
    "system": "System",
}


def _preview(r: Any, owner_id: str) -> str:
    """One line of the newest message for the chat list: 'You: ...' for the owner's own. Peer text: autoescaped by the template."""
    body = " ".join(unmarked(str(r["last_body"] or "")).split())
    if not body:
        return ""
    body = reveal(body[:110] + ("…" if len(body) > 110 else ""))
    return ("You: " if r["last_sender"] == owner_id else "") + body


def _kind_line(r: Any, others: list[Any]) -> str:
    """The conversation header's second line: what the chat is (kind and machine for a DM, member count for a room)."""
    if r["kind"] == "dm" and others:
        o = others[0]
        return " · ".join(x for x in (o.chip, o.machine) if x)
    return "channel" if r["kind"] == "channel" else "group"


def is_test_agent(agent_id: str) -> bool:
    return bool(TEST_AGENT.match(agent_id))


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _pretty(alias: str) -> str:
    return alias[:1].upper() + alias[1:]


def initials(label: str) -> str:
    words = [w for w in re.split(r"[\s#_./-]+", label) if w]
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return (words[0][:2] if words else "?").upper()


class Who:
    """How one agent is shown: alias or display name, a kind chip, and whether it is gone / a test agent."""

    def __init__(self, row: Any, aliases: list[str], owner_id: str) -> None:
        self.id: str = row["agent_id"]
        self.machine: str = (row["machine"] or "") if "machine" in row.keys() else ""
        self.kind: str = row["kind"]
        self.owner = self.id == owner_id
        dn = (row["display_name"] or "").strip()
        if self.owner:
            self.plain = "You"
        elif aliases:
            self.plain = _pretty(aliases[0])
        elif dn and dn != self.id:
            self.plain = plain(dn, 40)
        else:
            self.plain = self.id
        # TASK-241b: shown with the verified id beside it; `plain` is only for initials
        self.name = self.plain if self.owner else owner_label(self.id, self.plain)
        self.aliases = aliases
        self.chip: str = (
            "Service" if services.is_service(self.id) else (KIND_LABEL.get(self.kind) or self.kind)
        )
        self.revoked = bool(row["revoked_at"])
        exp = _parse(row["expires_at"])
        self.expired = exp is not None and exp <= datetime.now(UTC)
        self.test = is_test_agent(self.id)

    @property
    def gone(self) -> bool:
        return self.revoked or self.expired


def _kind_of(r: Any, owner_id: str, members: list[Who]) -> str:
    if r["kind"] == "dm":
        return "agents" if any(m.owner for m in members) else "a2a"
    if r["created_by"] == "system" and r["kind"] == "channel":
        return "system"
    return "agents"


def _rule_reason(
    r: Any,
    members: list[Who],
    unread: int,
    last: datetime | None,
    now: datetime,
    section: str,
    cfg: Any,
    test_room: bool = False,
) -> str | None:
    """The automatic rules (TASK-187: N days and the two switches come from the retention settings). None = no rule matches.
    TASK-192: a TEST room (below) is filed away whatever the two switches say: test conversations are always cleaned up."""
    if section == "system" or r["team_live"]:
        return None  # the feeds and the room of a running team are never filed away by a rule
    others = [m for m in members if not m.owner]
    if test_room:
        return "test conversation"
    owner_in = any(m.owner for m in members)
    if not (cfg.owner_rooms if owner_in else cfg.auto_archive):
        return None
    if any(m.gone for m in others):
        return "a member is revoked or expired"
    if any(m.test for m in others):
        return "test agent"  # filed away (reversible, gated by the switches); only a TEST ROOM (above) is also deleted
    if unread:
        return None  # something unread is never hidden by the quiet rule
    created = _parse(r["created_at"])
    newest = max([t for t in (last, created) if t is not None], default=None)
    if newest is not None and now - newest > timedelta(days=cfg.archive_days):
        return f"quiet for {cfg.archive_days}+ days"
    return None


def is_test_room(r: Any, posters: set[str], owner_id: str) -> bool:
    """TASK-192: a room made by a test identity, or where EVERY non-owner poster is a test identity (the one-off build-ops rooms of the manual
    red-team runs: made by the owner, posted in by ci-notes, now only the owner). Deliberately NOT "has a test member": a real shared channel
    such as agents-direct has the red-team identity in it, and a test room is DELETED after 7 days, not just filed away."""
    if is_test_agent(r["created_by"] or ""):
        return True
    outside = {p for p in posters if p != owner_id}
    return bool(outside) and all(is_test_agent(p) for p in outside)


async def build(
    db: Database,
    owner_id: str,
    now: datetime | None = None,
    cfg: Any = None,
    only: str | None = None,
) -> dict[str, Any]:
    from hub.console import retention

    now = now or datetime.now(UTC)
    cfg = cfg or await retention.load(db)
    rooms = await db.fetchall(
        "SELECT r.id, r.name, r.kind, r.topic, r.created_by, r.created_at, r.console_state, r.console_state_by, r.console_state_at,"
        " EXISTS(SELECT 1 FROM teams t WHERE t.room_id = r.id AND t.status != 'archived') AS team_live,"
        " EXISTS(SELECT 1 FROM teams t WHERE t.room_id = r.id AND r.topic = 'Team room: ' || t.name) AS says_team,"
        " (SELECT COUNT(*) FROM messages y WHERE y.room_id = r.id) AS n_messages,"
        " (SELECT MAX(created_at) FROM messages x WHERE x.room_id = r.id) AS last_activity,"
        " (SELECT substr(b.body, 1, 160) FROM messages b WHERE b.room_id = r.id AND b.kind IN ('text','task','handoff') ORDER BY b.seq DESC LIMIT 1) AS last_body,"
        " (SELECT b.sender_id FROM messages b WHERE b.room_id = r.id AND b.kind IN ('text','task','handoff') ORDER BY b.seq DESC LIMIT 1) AS last_sender,"
        " (SELECT last_read_seq FROM members o WHERE o.room_id = r.id AND o.agent_id = :me) AS my_read,"
        " (SELECT COUNT(*) FROM messages u WHERE u.room_id = r.id AND u.sender_id != :me AND "
        + services.not_automatic("u.sender_id")
        + " AND u.seq >"
        "   COALESCE((SELECT last_read_seq FROM members o2 WHERE o2.room_id = r.id AND o2.agent_id = :me), 2147483647)) AS unread"
        " FROM rooms r WHERE r.archived_at IS NULL AND (:only IS NULL OR r.id = :only)",
        {"me": owner_id, "only": only},
    )
    member_rows = await db.fetchall(
        "SELECT m.room_id, m.agent_id, a.kind, a.display_name, a.revoked_at, a.expires_at, a.machine"
        " FROM members m JOIN agents a ON a.id = m.agent_id WHERE (:only IS NULL OR m.room_id = :only) ORDER BY m.agent_id",
        {"only": only},
    )
    posters: dict[str, set[str]] = {}
    for p_ in await db.fetchall(
        "SELECT DISTINCT room_id, sender_id FROM messages WHERE (:only IS NULL OR room_id = :only)",
        {"only": only},
    ):
        posters.setdefault(p_["room_id"], set()).add(p_["sender_id"])
    aliases = await alias_mod.aliases_of(db)
    pinned = set(await pins_mod.pinned_ids(db, owner_id))
    online = {
        r["agent_id"]
        for r in await db.fetchall(
            "SELECT agent_id FROM presence WHERE status != 'offline' AND connected = 1"
        )
    }
    by_room: dict[str, list[Who]] = {}
    for m in member_rows:
        by_room.setdefault(m["room_id"], []).append(
            Who(m, aliases.get(m["agent_id"], []), owner_id)
        )

    sections: dict[str, list[dict[str, Any]]] = {
        "agents": [],
        "system": [],
        "a2a": [],
        "archive": [],
    }
    for r in rooms:
        members = by_room.get(r["id"], [])
        live = [
            m for m in members if not m.gone
        ]  # revoked/expired agents keep their row for history, not the count
        others = [m for m in members if not m.owner]
        section = _kind_of(r, owner_id, members)
        unread = r["unread"] if r["my_read"] is not None else 0
        last = _parse(r["last_activity"])
        # TASK-187: an auto-archived room that got a message since reopens (the owner's own archive stays put)
        state = r["console_state"]
        reopened = bool(
            state == "archived"
            and r["console_state_by"] == "auto"
            and r["last_activity"]
            and r["console_state_at"]
            and r["last_activity"] > r["console_state_at"]
        )
        if reopened:
            state = None
        is_pinned = r["id"] in pinned
        test_room = section != "system" and is_test_room(r, posters.get(r["id"], set()), owner_id)
        rule = (
            None
            if state in ("archived", "visible")
            or is_pinned  # TASK-191: a pinned chat is never filed away by a rule
            else _rule_reason(r, members, unread, last, now, section, cfg, test_room)
        )
        if state == "archived":
            reason = (
                "archived by you"
                if r["console_state_by"] != "auto"
                else (
                    _rule_reason(r, members, 0, last, now, section, cfg, test_room)
                    or "archived automatically"
                )
            )
        else:
            reason = rule
        pending = bool(
            rule
        )  # a rule matches and nothing has been written yet: the sweep will file it
        protected = section == "system" or bool(r["team_live"])
        if r["kind"] == "dm":
            names = (
                [m.name for m in members]
                if section == "a2a"
                else ["You", *[m.name for m in others]]
            )
            label = " ↔ ".join(names) or r["id"]
            chips = sorted({m.chip for m in others})
            avatar = initials(others[0].plain if others else label)
            q_names = [m.name for m in members] + [x for m in members for x in (m.id, *m.aliases)]
        else:
            # a team's own room is shown by the team's name as it is now (its topic), not by its address
            label = (r["topic"] if r["says_team"] else r["name"]) or r["id"]
            chips = []
            avatar = "#"
            # members are searchable only in small rooms, never in the system feeds: there every name would match every search
            q_names = (
                [x for m in members for x in (m.name, m.id, *m.aliases)]
                if len(members) <= SEARCH_MEMBERS_MAX and section != "system"
                else []
            )
        row = {
            "id": r["id"], "label": label, "avatar": avatar, "dm": r["kind"] == "dm", "chips": chips,
            "members": len(live), "unread": unread, "last": ago(r["last_activity"], now) if r["last_activity"] else "never",
            "last_ts": r["last_activity"] or "", "topic": r["topic"] or "", "section": section, "reason": reason,
            "state": state, "state_at": r["console_state_at"] or "", "by": r["console_state_by"], "reopened": reopened, "pending": pending,
            "protected": protected, "test_room": test_room, "n_messages": r["n_messages"], "owner_in": any(m.owner for m in members),
            "note": "Reopened by a new message" if reopened else "", "pin": SYSTEM_ORDER.index(r["name"]) if r["name"] in SYSTEM_ORDER else len(SYSTEM_ORDER),
            "q": " ".join([label, r["name"] or "", *q_names, r["topic"] or ""]).lower(),
            "title": others[0].name if (r["kind"] == "dm" and section == "agents" and others) else label,
            "pinned": is_pinned,
            "preview": _preview(r, owner_id),
            "peer": others[0].id if (r["kind"] == "dm" and others) else "",
            "online": bool(r["kind"] == "dm" and any(m.id in online for m in others)),
            "kind_line": _kind_line(r, others),
        }  # fmt: skip
        sections["archive" if reason else section].append(row)

    for key in (
        "agents",
        "a2a",
        "archive",
    ):  # unread first, then newest first (stable sorts, last key applied first)
        sections[key].sort(key=lambda x: x["label"].lower())
        sections[key].sort(key=lambda x: x["last_ts"], reverse=True)
        sections[key].sort(key=lambda x: x["unread"] == 0)
    sections["system"].sort(key=lambda x: (x["pin"], x["label"].lower()))
    order = (
        ("agents", "Agents", "Channels with agents and your direct messages"),
        ("system", "System", "Feeds the hub writes to"),
        ("a2a", "Agent-to-agent DMs", "Conversations between agents (you are not in them)"),
        ("archive", "Archive", "Finished, expired or test conversations; nothing is deleted"),
    )
    out = [
        {"key": k, "title": t, "hint": h, "rows": sections[k], "unread": sum(r["unread"] for r in sections[k]), "count": len(sections[k])}
        for k, t, h in order
    ]  # fmt: skip
    return {"sections": out, "unread": sum(s["unread"] for s in out if s["key"] != "archive")}


async def set_state(db: Database, actor: str, room_id: str, state: str) -> bool:
    """Owner action: 'archived' files the room away, 'visible' pulls it out of the (automatic) Archive. Audited; False = no such room."""
    from hub.auth.audit import audit

    if state not in ("archived", "visible"):
        raise ValueError("state")
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE rooms SET console_state=?, console_state_by='owner', console_state_at=? WHERE id=?",
            (state, now_iso(), room_id),
        )
        if cur.rowcount != 1:
            return False
        if state == "archived":  # TASK-191: a chat you file away is no longer pinned
            await c.execute("DELETE FROM chat_pins WHERE room_id = ?", (room_id,))
        await audit(
            c,
            actor,
            "console.room.archive" if state == "archived" else "console.room.unarchive",
            room_id,
        )
    return True


async def agent_picker(db: Database, owner_id: str) -> list[dict[str, Any]]:
    """Live agents the owner can start a DM with, for the New DM page: readable names, kind chip, whether a DM exists."""
    aliases = await alias_mod.aliases_of(db)
    notes = await forward.notes(db)
    rows = await db.fetchall(
        "SELECT a.id AS agent_id, a.kind, a.display_name, a.revoked_at, a.expires_at FROM agents a"
        " WHERE a.revoked_at IS NULL AND a.kind NOT IN ('system','human') AND a.id != ?"
        " AND (a.expires_at IS NULL OR a.expires_at > ?) ORDER BY a.id LIMIT 300",
        (owner_id, now_iso()),
    )
    out = []
    for r in rows:
        w = Who(r, aliases.get(r["agent_id"], []), owner_id)
        if w.test or services.is_service(
            w.id
        ):  # background services are programs: nothing to message
            continue
        out.append({"id": w.id, "name": w.name, "chip": w.chip, "aliases": w.aliases, "avatar": initials(w.plain),
                    "note": notes.get(w.id, ""), "q": " ".join([w.name, w.id, *w.aliases, w.chip]).lower()})  # fmt: skip
    # SEND-ONLY-FORWARD: who reads comes first ("Jarvis" finds the orchestrator before the voice that only sends)
    out.sort(key=lambda x: (bool(x["note"]), x["name"].lower()))
    return out
