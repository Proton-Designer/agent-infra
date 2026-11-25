"""Pinned chats (TASK-191): the owner's pinned tiles, stored in the hub DB (chat_pins), ordered. Read + owner-only writes (the routes
check the console session and CSRF). A pinned chat is never auto-archived or auto-deleted (rooms_view / retention honour `pinned`)."""

from __future__ import annotations

from hub.auth.audit import audit
from hub.db.conn import Database
from hub.db.util import now

MAX_PINS = 30  # tiles shown: PINNED_SHOWN, the rest behind "+N"


async def pinned_ids(db: Database, owner_id: str) -> list[str]:
    """Pinned room ids, in tile order (oldest pin first)."""
    rows = await db.fetchall(
        "SELECT room_id FROM chat_pins WHERE owner_id = ? ORDER BY position, pinned_at", (owner_id,)
    )
    return [r["room_id"] for r in rows]


async def set_pins(db: Database, owner_id: str, room_ids: list[str], on: bool) -> int:
    """Pin (on) or unpin (off) these rooms; unknown rooms are ignored. Returns how many rows changed. Audited."""
    changed = 0
    async with db.write() as c:
        for rid in dict.fromkeys(room_ids):
            exists = await (await c.execute("SELECT 1 FROM rooms WHERE id = ?", (rid,))).fetchone()
            if exists is None:
                continue
            if on:
                top = await (
                    await c.execute(
                        "SELECT COALESCE(MAX(position), 0) + 1 FROM chat_pins WHERE owner_id = ?",
                        (owner_id,),
                    )
                ).fetchone()
                count = await (
                    await c.execute(
                        "SELECT COUNT(*) FROM chat_pins WHERE owner_id = ?", (owner_id,)
                    )
                ).fetchone()
                if count and count[0] >= MAX_PINS:
                    break
                cur = await c.execute(
                    "INSERT OR IGNORE INTO chat_pins(owner_id, room_id, position, pinned_at) VALUES (?,?,?,?)",
                    (owner_id, rid, top[0] if top else 1, now()),
                )
            else:
                cur = await c.execute(
                    "DELETE FROM chat_pins WHERE owner_id = ? AND room_id = ?", (owner_id, rid)
                )
            if on:  # pinning an archived chat brings it back (the tile would otherwise never show)
                await c.execute(
                    "UPDATE rooms SET console_state='visible', console_state_by='owner', console_state_at=? WHERE id=? AND console_state='archived'",
                    (now(), rid),
                )
            if cur.rowcount:
                changed += 1
                await audit(c, owner_id, "console.chat.pin" if on else "console.chat.unpin", rid)
    return changed
