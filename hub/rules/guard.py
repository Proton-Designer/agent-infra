"""A locked rule is Ayman's floor, so nobody else may change a team so that one stops applying to somebody (his decision on
the R1 review). Every write that archives a team, changes its members or changes an agent's platform goes through here: the floors are read
before and after inside the same transaction, and a lower one rolls it back (403) and records a violation by whoever asked.

Floors are compared per ruleset, so a locked rule of a mode that is not active now counts too."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import aiosqlite

from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.rooms.errors import HubError
from hub.rules import service
from hub.rules.catalog import CATALOG
from hub.rules.resolve import matches, strictness

Floors = dict[
    tuple[str, str], Any
]  # (ruleset, rule key) -> the strictest locked value that reaches the agent


async def floors(db: Database, agent_id: str) -> Floors:
    agent, forbidding = await service._agent(db, agent_id, None)
    stored = [service._rule(r) for r in await db.fetchall("SELECT * FROM rules")]
    stored += service._policy_rules(
        [r for r in stored if r.ruleset == service.DEFAULT_ID], forbidding
    )
    out: Floors = {}
    for r in stored:
        if not r.locked or not matches(r.scope_kind, r.scope_id, r.conditions, agent, True):
            continue
        at = (r.ruleset, r.key)
        if at not in out or strictness(CATALOG.get(r.key), r.value) > strictness(
            CATALOG.get(r.key), out[at]
        ):
            out[at] = r.value
    return out


def lowered(before: Floors, after: Floors) -> list[str]:
    """The keys whose floor went away or got looser."""
    gone = []
    for at, value in before.items():
        entry = CATALOG.get(at[1])
        if at not in after or (
            after[at] != value
            and (entry is None or strictness(entry, after[at]) < strictness(entry, value))
        ):
            gone.append(at[1])
    return sorted(set(gone))


class _Undo(Exception):
    """Rolls the transaction back (a refused change, or one that was only tried)."""


@asynccontextmanager
async def _guarded(
    db: Database, actor: str, trusted: bool, agents_sql: str, key: str, what: str, dry: bool = False
) -> AsyncIterator[aiosqlite.Connection]:
    lost: dict[str, list[str]] = {}
    try:
        async with db.write() as c:
            before: dict[str, Floors] = {}
            if not trusted:
                # an identity the provision run has not created yet has nothing that could stop applying
                for row in await db.fetchall(agents_sql, (key,)):
                    before[row["id"]] = await floors(db, row["id"])
            yield c
            for agent_id, had in before.items():
                if gone := lowered(had, await floors(db, agent_id)):
                    lost[agent_id] = gone
            if lost or dry:
                raise _Undo
    except _Undo:
        pass
    if not lost:
        return
    keys = sorted({k for gone in lost.values() for k in gone})
    detail = f"refused {what}: it would drop locked rule(s) {', '.join(keys)} for {', '.join(sorted(lost))}"
    await service.record_violation(db, actor, keys[0], detail, "hub")
    raise HubError(
        403, f"only Ayman can do this: it would drop the locked rule(s) {', '.join(keys)}"
    )


def guarded_write(
    db: Database,
    ctx: AuthContext,
    team_id: str,
    what: str,
    *,
    by: str | None = None,
    dry: bool = False,
) -> AbstractAsyncContextManager[aiosqlite.Connection]:
    """THE write transaction for anything that archives a team or changes who is in it and as what. If a member of the team
    comes out of it with a lower locked floor, nothing is written and the caller gets 403. Ayman is never stopped, nor is
    work he asked for (`by`). `dry` writes nothing either way: it asks whether a later change would be allowed."""
    trusted = (ctx.agent_id == "ayman" and ctx.tier == "owner") or by == "ayman"
    members = (
        "SELECT a.id FROM team_members m JOIN agents a ON a.id=m.agent_id"
        " WHERE m.team_id=? AND m.removed_at IS NULL"
    )
    return _guarded(db, ctx.agent_id, trusted, members, team_id, f"{what} (team {team_id})", dry)


def guarded_agent_write(
    db: Database, actor: str, agent_id: str, what: str
) -> AbstractAsyncContextManager[aiosqlite.Connection]:
    """The same for a write that changes what one agent IS (its platform comes from its wake type). `actor` is the
    authenticated agent id."""
    return _guarded(
        db,
        actor,
        actor == "ayman",
        "SELECT id FROM agents WHERE id=?",
        agent_id,
        f"{what} of {agent_id}",
    )


async def check_leaving(db: Database, ctx: AuthContext, team_id: str) -> None:
    """Would everyone leaving (the team being archived later by a host run) be allowed? Writes nothing."""
    async with guarded_write(db, ctx, team_id, "archiving the team", dry=True) as c:
        await c.execute(
            "UPDATE team_members SET removed_at='now' WHERE team_id=? AND removed_at IS NULL",
            (team_id,),
        )
