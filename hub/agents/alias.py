"""Agent aliases (TASK-121): `duet` -> `oauth-claude-ai-cb7f`. An alias is only a NAME for lookups; it never changes who sent a
message (that is the real id from the token) and it shares the agent-id namespace (no alias equals a real agent id, no agent id
equals an alias)."""

from __future__ import annotations

import re
from typing import Any

from hub.auth.audit import audit
from hub.db.conn import Database
from hub.db.util import now

ALIAS = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")  # the same shape as an agent id / mention
PROTECTED = frozenset(
    {"ayman", "system"}
)  # never aliased: a lookalike of the owner or the hub is an impersonation aid


class AliasError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


async def resolve(db: Database, name: str) -> str:
    """The agent id for `name`: the target of the alias when there is one, else `name` unchanged (a real id always wins: the
    namespaces never overlap, so there is no ambiguity)."""
    row = await db.fetchone("SELECT agent_id FROM agent_aliases WHERE alias=?", (name,))
    return str(row["agent_id"]) if row else name


async def resolve_many(db: Database, names: list[str]) -> list[str]:
    """Resolve each, keep the order, drop duplicates (two names for one agent are one mention)."""
    return list(dict.fromkeys([await resolve(db, n) for n in names]))


async def aliases_of(db: Database) -> dict[str, list[str]]:
    rows = await db.fetchall("SELECT alias, agent_id FROM agent_aliases ORDER BY alias")
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["agent_id"], []).append(r["alias"])
    return out


async def taken(db: Database, name: str) -> bool:
    """Is `name` an alias (used by agent creation to refuse an id that an alias already owns)."""
    return await db.fetchone("SELECT 1 FROM agent_aliases WHERE alias=?", (name,)) is not None


async def set_alias(db: Database, actor: str | None, alias: str, agent_id: str) -> dict[str, Any]:
    if not ALIAS.match(alias):
        raise AliasError(
            422, "invalid", "alias: a-z0-9._- , 1-64 chars, starting with a letter or digit"
        )
    if alias in PROTECTED or agent_id in PROTECTED:
        raise AliasError(
            422, "protected", f"{sorted(PROTECTED)} can neither be aliased nor be an alias"
        )
    async with db.write() as c:
        async with c.execute("SELECT 1 FROM agents WHERE id=?", (alias,)) as cur:
            if await cur.fetchone() is not None:
                raise AliasError(409, "collision", f"{alias!r} is a real agent id")
        async with c.execute(
            "SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,)
        ) as cur:
            if await cur.fetchone() is None:
                raise AliasError(404, "not_found", f"no active agent {agent_id!r}")
        async with c.execute("SELECT agent_id FROM agent_aliases WHERE alias=?", (alias,)) as cur:
            old = await cur.fetchone()
        if old is not None and old["agent_id"] != agent_id:
            raise AliasError(
                409,
                "taken",
                f"alias {alias!r} already points at {old['agent_id']}; remove it first",
            )
        if old is None:
            await c.execute(
                "INSERT INTO agent_aliases(alias, agent_id, created_at) VALUES (?,?,?)",
                (alias, agent_id, now()),
            )
            await audit(c, actor, "agent.alias", agent_id, {"alias": alias})
    return {"alias": alias, "agent_id": agent_id, "created": old is None}


async def remove_alias(db: Database, actor: str | None, alias: str) -> dict[str, Any]:
    async with db.write() as c:
        async with c.execute("SELECT agent_id FROM agent_aliases WHERE alias=?", (alias,)) as cur:
            old = await cur.fetchone()
        if old is None:
            raise AliasError(404, "not_found", f"no alias {alias!r}")
        await c.execute("DELETE FROM agent_aliases WHERE alias=?", (alias,))
        await audit(c, actor, "agent.unalias", old["agent_id"], {"alias": alias})
    return {"alias": alias, "agent_id": old["agent_id"]}
