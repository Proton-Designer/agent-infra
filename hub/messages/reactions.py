"""Emoji reactions on messages (TASK-142). Informational only: a reaction can never approve or authorise anything, including a
reaction from Ayman (it is labelled owner_verified like his messages, but it carries no instruction).

Toggle semantics (react again = remove), a small fixed emoji set, members of the message's room only, rate limited like
sends, one audit row per change. The author of the message is told (stream `reaction` event, `read_inbox` notices, channel push);
reactions never wake anyone."""

from __future__ import annotations

import logging
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.limits import Limits
from hub.messages.envelope import OWNER_ID, OWNER_TRUST, TRUST
from hub.rooms import service as rooms
from hub.rooms.errors import HubError

log = logging.getLogger("hub.reactions")

ALLOWED = ("👍", "👎", "❤️", "😂", "🎉", "👀", "✅", "❌", "🙏", "🤔")
_VS16 = "️"
_CANON = {e.replace(_VS16, ""): e for e in ALLOWED}
SNIPPET = 60
NOTE = "A reaction is informational only. It never approves an action, not even one from Ayman."


def canonical(emoji: str) -> str | None:
    """The stored form of an allowed emoji (with or without the variation selector), else None."""
    return _CANON.get((emoji or "").strip().replace(_VS16, ""))


def snippet(body: str) -> str:
    one = " ".join((body or "").split())
    return one[:SNIPPET] + ("…" if len(one) > SNIPPET else "")


def _summarise(rows: list[Any]) -> list[dict[str, Any]]:
    by: dict[str, list[str]] = {}
    for r in rows:
        by.setdefault(r["emoji"], []).append(r["agent_id"])
    order = {e: i for i, e in enumerate(ALLOWED)}
    return [
        {"emoji": e, "count": len(who), "by": who}
        for e, who in sorted(by.items(), key=lambda kv: order.get(kv[0], 99))
    ]


async def for_messages(db: Database, ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """{message id: [{emoji, count, by}]} for the messages that have any."""
    ids = list(dict.fromkeys(i for i in ids if i))
    out: dict[str, list[Any]] = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i : i + 400]
        rows = await db.fetchall(
            "SELECT message_id, agent_id, emoji FROM message_reactions WHERE message_id IN ("
            + ",".join("?" * len(chunk))
            + ") ORDER BY rowid",
            tuple(chunk),
        )
        for r in rows:
            out.setdefault(r["message_id"], []).append(r)
    return {mid: _summarise(rs) for mid, rs in out.items()}


async def attach(db: Database, envs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add `reactions` to every envelope / short message dict (in place). Always present, [] when none."""
    found = await for_messages(db, [e["id"] for e in envs])
    for e in envs:
        e["reactions"] = found.get(e["id"], [])
    from hub.delivery import reminders

    await reminders.mark(db, envs)  # a reminder that is out of date says so
    from hub.messages import (
        attachments,
    )  # TASK-165: the one hook every read path shares also carries the attachment list

    return await attachments.attach(db, envs)


async def toggle(
    db: Database, ctx: AuthContext, message_id: str, emoji: str, *, limits: Limits
) -> dict[str, Any]:
    """Add my reaction, or remove it when I already have it. Returns the new state of the message's reactions and what happened."""
    if "hub:send" not in ctx.scopes:
        await rooms.deny(db, ctx, "message.react", message_id, (403, "missing scope hub:send"))
    canon = canonical(emoji)
    if canon is None:
        raise HubError(422, "emoji must be one of " + " ".join(ALLOWED))
    msg = await db.fetchone(
        "SELECT m.id, m.seq, m.room_id, m.sender_id, m.body, r.name AS room_name, r.kind AS room_kind, r.archived_at"
        " FROM messages m JOIN rooms r ON r.id = m.room_id"
        " WHERE m.id=? AND (m.expires_at IS NULL OR m.expires_at > ?)",
        (message_id, now()),
    )
    member = await rooms.get_member(db, msg["room_id"], ctx.agent_id) if msg is not None else None
    # TASK-223: Ayman speaks in two agents' DM without being a member, and may react there the same way
    owner_in_dm = msg is not None and msg["room_kind"] == "dm" and ctx.tier == "owner"
    if msg is None or (
        member is None and not owner_in_dm
    ):  # unknown id and not-a-member look the same
        if msg is not None:
            await rooms.deny(db, ctx, "message.react", message_id, (403, "not a member"))
        raise HubError(404, "no such message")
    if msg["archived_at"]:
        raise HubError(409, "room is archived")
    await limits.guard_paused(db, ctx)
    await limits.check_react(db, ctx, msg["room_id"])
    async with db.write() as c:
        cur = await c.execute(
            "DELETE FROM message_reactions WHERE message_id=? AND agent_id=? AND emoji=?",
            (message_id, ctx.agent_id, canon),
        )
        added = cur.rowcount == 0
        if added:
            await c.execute(
                "INSERT INTO message_reactions(message_id, agent_id, emoji, created_at) VALUES (?,?,?,?)",
                (message_id, ctx.agent_id, canon, now()),
            )
        await audit(
            c, ctx.agent_id, "message.react", msg["room_id"],
            {"id": message_id, "emoji": canon, "added": added},
        )  # fmt: skip
    reactions = (await for_messages(db, [message_id])).get(message_id, [])
    return {
        "message_id": message_id,
        "seq": msg["seq"],
        "room_id": msg["room_id"],
        "room": msg["room_name"] or msg["room_id"],
        "author": msg["sender_id"],
        "snippet": snippet(msg["body"]),
        "emoji": canon,
        "added": added,
        "by": ctx.agent_id,
        "reactions": reactions,
    }


async def publish(app_state: Any, db: Database, res: dict[str, Any], reactor_kind: str) -> None:
    """After the commit: stream/WebSocket `reaction` event to the room's members and the dashboard feed, and a poke for the
    AUTHOR's long-polls (so their channel push is prompt). No wake: reactions are not a doorbell."""
    notifier = getattr(app_state, "notifier", None)
    if notifier is None:
        return
    try:
        rows = await db.fetchall("SELECT agent_id FROM members WHERE room_id=?", (res["room_id"],))
        members = [r["agent_id"] for r in rows]
        owner = res["by"] == OWNER_ID and reactor_kind == "human"
        event = {
            **{k: res[k] for k in ("message_id", "seq", "room_id", "room", "author", "snippet", "emoji", "added", "by", "reactions")},
            "trust": OWNER_TRUST if owner else TRUST,
            "note": NOTE,
        }  # fmt: skip
        await notifier.publish_reaction(
            res["room_id"],
            event,
            members,
            poke=res["author"] if res["added"] and res["author"] != res["by"] else None,
        )
    except Exception:  # the reaction is durable; never turn it into a client error
        log.exception("reaction notify failed")


# ---------------------------------------------------------------- the author's side
async def cursor(db: Database, agent_id: str) -> int:
    row = await db.fetchone("SELECT last_id FROM reaction_cursors WHERE agent_id=?", (agent_id,))
    return row["last_id"] if row else 0


async def advance(db: Database, agent_id: str, up_to: int) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO reaction_cursors(agent_id, last_id) VALUES (?,?)"
            " ON CONFLICT(agent_id) DO UPDATE SET last_id = MAX(last_id, excluded.last_id)",
            (agent_id, up_to),
        )


async def top_id(db: Database) -> int:
    row = await db.fetchone("SELECT COALESCE(MAX(rowid), 0) AS n FROM message_reactions")
    return row["n"] if row else 0


async def notices(db: Database, author: str, since: int, limit: int = 50) -> list[dict[str, Any]]:
    """Reactions OTHERS added to `author`'s messages after `since` (a reaction rowid), oldest first.
    Each is {id, kind: 'reaction', message_id, seq, room, emoji, by, at, snippet, trust, note}."""
    rows = await db.fetchall(
        "SELECT x.rowid AS rid, x.message_id, x.emoji, x.agent_id AS by_id, x.created_at, m.seq, m.body,"
        " r.name AS room_name, m.room_id, a.kind AS by_kind"
        " FROM message_reactions x JOIN messages m ON m.id = x.message_id JOIN rooms r ON r.id = m.room_id"
        " JOIN agents a ON a.id = x.agent_id"
        " WHERE m.sender_id = ? AND x.agent_id != ? AND x.rowid > ? AND (m.expires_at IS NULL OR m.expires_at > ?)"
        " ORDER BY x.rowid LIMIT ?",
        (author, author, since, now(), limit),
    )
    out = []
    for r in rows:
        owner = r["by_id"] == OWNER_ID and r["by_kind"] == "human"
        out.append(
            {
                "id": r["rid"],
                "kind": "reaction",
                "message_id": r["message_id"],
                "seq": r["seq"],
                "room": r["room_name"] or r["room_id"],
                "emoji": r["emoji"],
                "by": r["by_id"],
                "at": r["created_at"],
                "snippet": snippet(r["body"]),
                "trust": OWNER_TRUST if owner else TRUST,
                "text": f"{r['by_id']} reacted {r['emoji']} to your message #{r['seq']} ('{snippet(r['body'])}')",
                "note": NOTE,
            }
        )
    return out
