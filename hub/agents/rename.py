"""DOOR-ID-NEUTRAL: give an agent another id. Every row that names it moves in one write (its tokens, sign-ins, personas,
memberships, messages and DM rooms), and the old id stays as an alias, so whoever writes to it still reaches the agent. The audit
log is append-only and keeps the old id. The hub holds ids in memory: restart it afterwards."""

from __future__ import annotations

from typing import Any

from hub.agents import door
from hub.agents.alias import ALIAS, PROTECTED, AliasError
from hub.auth.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.rooms.service import dm_room_id

HISTORY = "audit_log"
# Which columns hold agent ids is named here, never guessed from the values: an id can be a word the hub stores for something else
# ("lead" is also every team's lead role). tests/mcp/test_door_unnamed.py fails when the schema gets a column that is not classified.
ID_NAMES = frozenset(
    "agent_id sender_id owner_id author_id assignee_id asker_id uploader_id door_id lead_agent_id parent_agent_id reviewer_id"
    " parent_id verdict_by created_by updated_by resolved_by answered_by asked_by decided_by added_by uploaded_by console_state_by"
    " said_by pressed_by superseded_by reporter sender actor inbox_to room_id".split()
)
ID_COLUMNS = frozenset(
    {
        ("agents", "id"),
        ("agents", "owner"),
        ("rooms", "id"),
        ("task_blockers", "on_id"),
        ("attention_items", "source"),
        ("card_second_reviews", "named_by"),
        ("sleep_settings", "id"),
        ("sleep_settings", "set_by"),
    }
)
# a column that holds an agent's id only in some rows: which ones
ONLY = {
    ("domain_owners", "owner_id"): " AND owner_kind='agent'",
    ("sleep_settings", "id"): " AND kind='agent'",  # its other rows hold team ids
}
JSON_LISTS = (("messages", "mentions"), ("messages", "cc"), ("goals", "authors"))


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
            out += [
                (table, r["name"])
                for r in await cur.fetchall()
                if r["name"] in ID_NAMES or (table, r["name"]) in ID_COLUMNS
            ]
    return out


async def _move(c: Any, columns: list[tuple[str, str]], old: str, new: str) -> int:
    moved = 0
    for table, col in columns:  # names from the schema itself
        only = ONLY.get((table, col), "")
        cur = await c.execute(
            f'UPDATE "{table}" SET "{col}"=? WHERE "{col}"=?{only}',  # noqa: S608
            (new, old),
        )
        moved += cur.rowcount
    return moved


async def rename(db: Database, actor: str | None, old: str, new: str) -> dict[str, Any]:
    if not ALIAS.match(new) or new in PROTECTED or old in PROTECTED:
        raise AliasError(422, "invalid", "not an agent id that may be used here")
    async with db.write() as c:
        await c.execute("PRAGMA defer_foreign_keys=ON")  # until the commit
        async with c.execute(
            "SELECT kind, trust_tier, parent_id FROM agents WHERE id=?", (old,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise AliasError(404, "unknown", f"no agent {old}")
        # an agent on a machine also has its id in files and in the Keychain, which no write here reaches
        if (
            row["kind"] not in door.KINDS
            or row["trust_tier"] not in ("public", "external")
            or row["parent_id"]
        ):
            raise AliasError(
                422,
                "not_a_connector",
                f"{old} is no chat connector: only a connector's id can be changed",
            )
        async with c.execute(
            "SELECT 1 FROM agents WHERE id=? UNION ALL SELECT 1 FROM agent_aliases WHERE alias=?", (new, new)
        ) as cur:  # fmt: skip
            if await cur.fetchone() is not None:
                raise AliasError(409, "taken", f"{new} is an agent id or an alias already")
        # a break of the loop limit names its agents in one text and in its key: it ends here, which only lets them write sooner
        await c.execute(
            # `refused` too: in a break of three or more it may hold one who is not in `agents`
            "DELETE FROM loop_breaks WHERE instr(',' || agents || ',', ?1) > 0 OR instr(',' || refused || ',', ?1) > 0",
            (f",{old},",),
        )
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
        for table, col in JSON_LISTS:
            await c.execute(
                f"UPDATE {table} SET {col}=replace({col}, ?, ?) WHERE instr({col}, ?) > 0",  # noqa: S608 (fixed names)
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
                    f'SELECT 1 FROM "{table}" WHERE "{col}"=?{ONLY.get((table, col), "")} LIMIT 1',  # noqa: S608
                    (value,),
                ) as cur:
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
