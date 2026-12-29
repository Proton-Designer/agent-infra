"""DOOR-ID-NEUTRAL: give an agent another id. Every row that names it moves in one write (its tokens, sign-ins, personas,
memberships, messages and DM rooms), and the old id stays as an alias, so whoever writes to it still reaches the agent. The audit
log is append-only and keeps the old id. The hub holds ids in memory: restart it afterwards."""

from __future__ import annotations

from typing import Any

from hub.agents.alias import ALIAS, PROTECTED, AliasError
from hub.auth.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.rooms.service import dm_room_id

HISTORY = "audit_log"
# words somebody wrote: never rewritten, even when a whole value is the id
PROSE = frozenset({"body", "title", "text", "note", "detail", "cmd", "topic", "display_name"})


async def _columns(c: Any) -> list[tuple[str, str]]:
    async with c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND sql NOT LIKE 'CREATE VIRTUAL%'"
        " AND name NOT LIKE '%fts%'"
    ) as cur:
        tables = [r["name"] for r in await cur.fetchall()]
    out = []
    for table in tables:
        if table == HISTORY:
            continue
        async with c.execute("SELECT name FROM pragma_table_info(?)", (table,)) as cur:
            out += [(table, r["name"]) for r in await cur.fetchall() if r["name"] not in PROSE]
    return out


async def _move(c: Any, columns: list[tuple[str, str]], old: str, new: str) -> int:
    moved = 0
    for table, col in columns:  # names from the schema itself
        cur = await c.execute(f'UPDATE "{table}" SET "{col}"=? WHERE "{col}"=?', (new, old))  # noqa: S608
        moved += cur.rowcount
    return moved


async def rename(db: Database, actor: str | None, old: str, new: str) -> dict[str, Any]:
    if not ALIAS.match(new) or new in PROTECTED or old in PROTECTED:
        raise AliasError(422, "invalid", "not an agent id that may be used here")
    async with db.write() as c:
        await c.execute("PRAGMA defer_foreign_keys=ON")  # until the commit
        async with c.execute("SELECT 1 FROM agents WHERE id=?", (old,)) as cur:
            if await cur.fetchone() is None:
                raise AliasError(404, "unknown", f"no agent {old}")
        async with c.execute(
            "SELECT 1 FROM agents WHERE id=? UNION ALL SELECT 1 FROM agent_aliases WHERE alias=?", (new, new)
        ) as cur:  # fmt: skip
            if await cur.fetchone() is not None:
                raise AliasError(409, "taken", f"{new} is an agent id or an alias already")
        columns = await _columns(c)
        async with c.execute("SELECT id FROM rooms WHERE kind='dm'") as cur:
            rooms = [r["id"] for r in await cur.fetchall()]
        moved_rooms = {}
        for room in rooms:
            sides = room.split(":")[1:]
            if old in sides:
                other = next((s for s in sides if s != old), old)
                moved_rooms[room] = dm_room_id(new if other == old else other, new)
        moved = await _move(c, columns, old, new)
        for was, is_now in moved_rooms.items():
            moved += await _move(c, columns, was, is_now)
        # ids inside a longer value
        for col in ("mentions", "cc"):
            await c.execute(
                f"UPDATE messages SET {col}=replace({col}, ?, ?) WHERE instr({col}, ?) > 0",  # noqa: S608 (fixed names)
                (f'"{old}"', f'"{new}"', f'"{old}"'),
            )
        await c.execute(
            "UPDATE OR REPLACE hub_state SET key=substr(key, 1, length(key) - length(?)) || ? WHERE substr(key, -length(?) - 1)=?",
            (old, new, old, f":{old}"),
        )
        await c.execute(
            "UPDATE OR REPLACE fact_card_sent SET session_key=? || substr(session_key, length(?) + 1) WHERE substr(session_key, 1, length(?) + 1)=?",
            (new, old, old, f"{old}|"),
        )
        await c.execute(
            "UPDATE agents SET display_name=replace(display_name, ?, ?) WHERE parent_id=?",
            (f"persona of {old}", f"persona of {new}", new),
        )
        left = []
        for table, col in columns:
            for value in (old, *moved_rooms):
                async with c.execute(
                    f'SELECT 1 FROM "{table}" WHERE "{col}"=? LIMIT 1', (value,)
                ) as cur:  # noqa: S608
                    if await cur.fetchone() is not None:
                        left.append(f"{table}.{col}")
        async with c.execute("PRAGMA foreign_key_check") as cur:
            broken = len(list(await cur.fetchall()))
        if left or broken:  # raising rolls all of it back
            raise AliasError(
                500, "incomplete", f"not renamed: left {left[:5]}, {broken} broken references"
            )
        await c.execute(
            "INSERT INTO agent_aliases(alias, agent_id, created_at) VALUES (?,?,?)",
            (old, new, now()),
        )
        await audit(c, actor, "agent.rename", new, {"from": old, "rows": moved})
    return {"from": old, "to": new, "rows": moved, "dm_rooms": moved_rooms}
