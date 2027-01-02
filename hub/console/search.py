"""NIGHT-1 item 25: the one search of the console. What the hub itself holds, by name, grouped: teams, agents, projects, tasks,
chats and messages (Brain notes are asked apart: they come from another service and must never hold the rest back). Owner only.
Every title is other people's words: the page writes them as text, never as markup."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from hub.console import channels
from hub.console.text import reveal, unmarked
from hub.db.conn import Database

EACH = 6  # rows of one group: the next letter narrows it


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _clip(s: Any, n: int = 90) -> str:
    s = " ".join(str(reveal(str(s or ""))).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _with(label: str, owner: str) -> str:
    """A chat of the owner's is named by the other one, as in the list: "pal", not "ayman ↔ pal"."""
    who = label.split(" ↔ ")
    return " ↔ ".join(x for x in who if x != owner) if owner in who and len(who) > 1 else label


async def said(db: Database, owner: str, query: str, limit: int) -> list[dict[str, Any]]:
    """The newest messages that hold every word (or its beginning), each with the address that opens its chat at that message."""
    q = " ".join(query.split())[:80]
    words = re.findall(r"\w+", q)[:8]
    if not words or len(q) < 3:  # shorter would match most of what was ever said
        return []
    names = {r["id"]: _with(r["label"], owner) for r in await channels.rooms_list(db, owner)}
    rows = await db.fetchall(
        "SELECT m.id, m.room_id, m.sender_id, m.body, m.created_at, r.name FROM messages_fts f JOIN messages m ON m.seq = f.rowid"
        " JOIN rooms r ON r.id = m.room_id WHERE messages_fts MATCH ? AND r.archived_at IS NULL"
        " AND m.kind IN ('text','task','handoff') ORDER BY f.rowid DESC LIMIT ?",
        (" ".join(f'"{w}"*' for w in words), limit),
    )
    out = []
    for r in rows:
        text = " ".join(unmarked(str(reveal(r["body"]))).split())
        at = min((i for w in words if (i := text.casefold().find(w.casefold())) >= 0), default=0)
        cut = max(0, at - 30)  # the words found are in sight, not cut off at the end
        out.append(
            {
                "id": r["id"], "room": r["room_id"], "chat": names.get(r["room_id"]) or r["name"] or r["room_id"], "from": "You" if r["sender_id"] == owner else r["sender_id"],
                "text": ("…" if cut else "") + _clip(text[cut:]), "sent_at": r["created_at"],
                "href": f"/dashboard/channels/{quote(r['room_id'])}?m={quote(r['id'])}",
            }
        )  # fmt: skip
    return out


def _near(a: str, b: str) -> bool:
    """One wrong, missing or extra letter apart."""
    if abs(len(a) - len(b)) > 1:
        return False
    i = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    return a[i + 1 :] == b[i + 1 :] or a[i:] == b[i + 1 :] or a[i + 1 :] == b[i:]


async def _meant(db: Database, owner: str, q: str) -> str:
    """The question with each word the hub does not hold replaced by one it does, one letter apart."""
    rows = await db.fetchall(
        "SELECT name AS t FROM teams WHERE status != 'archived' UNION ALL SELECT id FROM agents WHERE revoked_at IS NULL"
        " UNION ALL SELECT title FROM goals WHERE archived_at IS NULL UNION ALL SELECT title FROM (SELECT title FROM tasks ORDER BY updated_at DESC LIMIT 1000)"
        " UNION ALL SELECT body FROM (SELECT body FROM messages WHERE kind IN ('text','task','handoff') ORDER BY seq DESC LIMIT 1000)"
    )
    texts = [str(r["t"] or "") for r in rows] + [
        str(r["label"]) for r in await channels.rooms_list(db, owner)
    ]
    known = {w for t in texts for w in re.findall(r"\w+", t.casefold())}
    out = []
    for word in q.casefold().split():
        if len(word) >= 4 and not any(w.startswith(word) for w in known):
            word = min((w for w in known if _near(word, w)), default=word)
        out.append(word)
    return " ".join(out)


async def find(db: Database, owner: str, query: str) -> list[dict[str, Any]]:
    """[{kind, label, hint, href?, drawer?}] in the order the groups are shown. Nothing for an empty question. A question that
    finds nothing is asked once more with a wrong letter mended."""
    q = " ".join(query.split())[:80]
    if not q:
        return []
    got = await _find(db, owner, q)
    if not got and len(q) >= 4 and (meant := await _meant(db, owner, q)) != q.casefold():
        return await _find(db, owner, meant)
    return got


async def _find(db: Database, owner: str, q: str) -> list[dict[str, Any]]:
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
        add("Chats", _with(r["label"], owner), "chat", href="/dashboard/channels/" + quote(r["id"]))
    for r in await said(db, owner, q, EACH):
        add("Messages", r["text"], r["from"], href=r["href"])
    return out
