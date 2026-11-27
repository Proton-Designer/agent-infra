"""A locked rule is Ayman's floor, so nobody else may change a team so that one stops applying to somebody (his decision on
the R1 review). The change is tried in a transaction that is always rolled back; if an agent ends up with a lower floor, the
change is refused (403, with the rules named) and recorded as a violation by whoever asked. Ayman is never stopped.

Floors are compared per ruleset, so a locked rule of a mode that is not active now counts too."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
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
    def __init__(self, lost: dict[str, list[str]]) -> None:
        super().__init__()
        self.lost = lost


async def check(
    db: Database,
    ctx: AuthContext,
    what: str,
    agent_ids: Iterable[str],
    change: Callable[[aiosqlite.Connection], Awaitable[None]],
) -> None:
    """Raise 403 if applying `change` would lower a locked floor of any of `agent_ids`. Writes nothing of the change."""
    if ctx.agent_id == "ayman" and ctx.tier == "owner":
        return
    lost: dict[str, list[str]] = {}
    try:
        async with db.write() as c:
            before: dict[str, Floors] = {}
            for a in set(agent_ids):
                # an identity the provision run has not created yet has nothing that could stop applying
                if await db.fetchone("SELECT 1 FROM agents WHERE id=?", (a,)):
                    before[a] = await floors(db, a)
            await change(c)
            for a, had in before.items():
                if gone := lowered(had, await floors(db, a)):
                    lost[a] = gone
            raise _Undo(lost)
    except _Undo as undone:
        lost = undone.lost
    if not lost:
        return
    keys = sorted({k for gone in lost.values() for k in gone})
    detail = f"refused {what}: it would drop locked rule(s) {', '.join(keys)} for {', '.join(sorted(lost))}"
    await service.record_violation(db, ctx.agent_id, keys[0], detail, "hub")
    raise HubError(
        403, f"only Ayman can do this: it would drop the locked rule(s) {', '.join(keys)}"
    )


async def check_role_changes(
    db: Database, ctx: AuthContext, team_id: str, roles: Mapping[str, str]
) -> None:
    async def change(c: aiosqlite.Connection) -> None:
        for agent_id, role in roles.items():
            await c.execute(
                "UPDATE team_members SET role_key=? WHERE team_id=? AND agent_id=? AND removed_at IS NULL",
                (role, team_id, agent_id),
            )

    await check(db, ctx, f"a role change in team {team_id}", roles, change)


async def check_leaving(
    db: Database, ctx: AuthContext, team_id: str, agent_ids: Iterable[str]
) -> None:
    ids = list(agent_ids)

    async def change(c: aiosqlite.Connection) -> None:
        for agent_id in ids:
            await c.execute(
                "UPDATE team_members SET removed_at=? WHERE team_id=? AND agent_id=?",
                ("now", team_id, agent_id),
            )

    await check(db, ctx, f"removing members from team {team_id}", ids, change)
