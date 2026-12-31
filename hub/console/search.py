"""NIGHT-1 item 25: the one search of the console. What the hub itself holds, by name, grouped: teams, agents, projects, tasks,
chats and messages (Brain notes are asked apart: they come from another service and must never hold the rest back). Owner only.
Every title is other people's words: the page writes them as text, never as markup."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from hub.console import channels
from hub.console.text import reveal
from hub.db.conn import Database

EACH = 6  # rows of one group: the next letter narrows it


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _clip(s: Any, n: int = 90) -> str:
    s = " ".join(str(reveal(str(s or ""))).split())
    return s if len(s) <= n else s[: n - 1] + "…"


async def find(db: Database, owner: str, query: str) -> list[dict[str, Any]]:
    """[{kind, label, hint, href?, drawer?}] in the order the groups are shown. Nothing for an empty question."""
    q = " ".join(query.split())[:80]
    if not q:
        return []
    like, out = _like(q), []

    def add(kind: str, label: Any, hint: Any = "", **where: str) -> None:
        out.append({"kind": kind, "label": _clip(label), "hint": _clip(hint, 40), **where})

    for r in await db.fetchall(
        "SELECT id, name, status FROM teams WHERE status != 'archived' AND name LIKE ? ESCAPE '\\' ORDER BY name LIMIT ?",
        (like, EACH),
    ):
        add("Teams", r["name"], r["status"], href="/dashboard/agents/teams/" + quote(r["id"]))
    for r in await db.fetchall(
        "SELECT id, purpose FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('human','system')"
        " AND (id LIKE ? ESCAPE '\\' OR display_name LIKE ? ESCAPE '\\') ORDER BY id LIMIT ?",
        (like, like, EACH),
    ):
        add("Agents", r["id"], "open the chat", href="/dashboard/dm/" + quote(r["id"]))
    for r in await db.fetchall(
        "SELECT g.id, g.title, g.status FROM goals g LEFT JOIN project_info p ON p.goal_id = g.id"
        " WHERE g.archived_at IS NULL AND p.deleted_at IS NULL AND g.title LIKE ? ESCAPE '\\' ORDER BY g.updated_at DESC LIMIT ?",
        (like, EACH),
    ):
        add("Projects", r["title"], r["status"], page="/dashboard/work", drawer="/dashboard/work/directives/" + quote(r["id"]))  # fmt: skip
    for r in await db.fetchall(
        "SELECT message_id, title, state, team_id FROM tasks WHERE title LIKE ? ESCAPE '\\' ORDER BY updated_at DESC LIMIT ?",
        (like, EACH),
    ):
        add("Tasks", r["title"], r["state"], page="/dashboard/work", drawer="/dashboard/work/loose/" + quote(r["message_id"]))  # fmt: skip
    low = q.casefold()
    rooms = [r for r in await channels.rooms_list(db, owner) if low in str(r["label"]).casefold()]
    for r in rooms[:EACH]:
        add("Chats", r["label"], "chat", href="/dashboard/channels/" + quote(r["id"]))
    words = re.findall(r"\w+", q)[:8]
    if words and len(q) >= 3:  # shorter would match most of what was ever said
        match = " ".join(f'"{w}"*' for w in words)
        for r in await db.fetchall(
            "SELECT m.room_id, m.sender_id, m.body, r.name FROM messages_fts f JOIN messages m ON m.seq = f.rowid"
            " JOIN rooms r ON r.id = m.room_id WHERE messages_fts MATCH ? AND r.archived_at IS NULL"
            " AND m.kind IN ('text','task','handoff') ORDER BY f.rowid DESC LIMIT ?",
            (match, EACH),
        ):
            add("Messages", r["body"], r["sender_id"], href="/dashboard/channels/" + quote(r["room_id"]))  # fmt: skip
    return out
