"""CLOUD-MEMBERS (HUB_CLOUD_MEMBERS, off by default): a cloud chat or session as a member of an agent team.

Such a member is an agent that signs in through a cloud connector: a named chat behind a shared one (hub/agents/personas.py), or one
with an address of its own. It has no window, no files and no token on any machine of ours, so what a local member gets from its host
it gets here: the team tools (TOOLS) on its connector, its place, its open cards and their handoffs in the first answer
(`start`), and a fresh session in place of a restart (`restart`). docs/runbooks/cloud-members.md has the whole comparison.

What it may do is what any member may: every tool asks the same services, and those ask team_members. Only Ayman makes one a member.
The connector lists the tools once an agent of it is in a team; a call by anybody else on it is refused. A persona is no wall between
the chats of one connector, so what its member may read, each of them could: a member that should be apart has its own address."""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from hub.agents import door
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.rooms.errors import HubError
from hub.teams import common as cm

ON = False
# of the full set, what an engineer or a reviewer works with. Not here: what is a lead's, and what needs a machine of ours
TOOLS = frozenset(
    "my_role team_info list_pipeline add_pipeline_task move_task block_task unblock_task ask_owner write_handoff handoff ledger_add "
    "ledger_read get_card list_directives get_directive get_directive_file ask_directive report_directive bind_branch".split()
)
# what is left while the team is paused: to see that it is, and to leave its state (a local member may write its RESUME_PLAN then)
WHILE_PAUSED = frozenset({"my_role", "team_info", "handoff", "write_handoff"})
CLOUD_ONLY = frozenset({"bind_branch"})  # a local member's git hook does this
HEARD_S = 15 * 60  # a call on the hub this recent: it is at work
WHO = f"(a.trust_tier='public' AND a.kind IN ({','.join(repr(k) for k in door.KINDS)}))"  # on `agents a`
_IN_TEAM = (
    "SELECT 1 FROM team_members m JOIN teams t ON t.id=m.team_id AND t.status!='archived' JOIN agents a ON a.id=m.agent_id"
    f" AND a.revoked_at IS NULL AND {WHO} WHERE m.removed_at IS NULL AND m.cloud_ok=1 AND "
)


NO_REPORTS = "a cloud member has no reports"


def need_owner(ctx: AuthContext) -> None:
    """Every chat of that connector could read what the team reads (team_members.cloud_ok keeps that it was Ayman's word)."""
    if not cm.is_owner(ctx):
        raise HubError(403, "only the owner can add a cloud chat to a team")


def configure(on: bool) -> None:
    global ON
    ON = on


async def is_cloud(db: Database, agent_id: str) -> bool:
    sql = f"SELECT 1 FROM agents a WHERE a.id=? AND a.revoked_at IS NULL AND {WHO}"
    return ON and await db.fetchone(sql, (agent_id,)) is not None


async def is_member(db: Database, agent_id: str, team_id: str | None = None) -> bool:
    """A cloud agent that Ayman put in a team (in this one)."""
    sql = _IN_TEAM + "m.agent_id=? AND (? IS NULL OR m.team_id=?)"
    return ON and await db.fetchone(sql, (agent_id, team_id, team_id)) is not None


async def addable(db: Database) -> list[str]:
    """The cloud chats the team page offers: those in no team. In two, one would rest only with both paused (`rests`), and the
    paused team's cards would still ring it."""
    sql = (
        f"SELECT a.id FROM agents a WHERE a.revoked_at IS NULL AND {WHO} AND NOT EXISTS (SELECT 1 FROM team_members m"  # noqa: S608
        " JOIN teams t ON t.id=m.team_id AND t.status!='archived' WHERE m.agent_id=a.id AND m.removed_at IS NULL) ORDER BY a.id"
    )
    return [r["id"] for r in await db.fetchall(sql)] if ON else []


# ---- the right to tasks ------------------------------------------------------------------------------------------------------
# A chat never has more than its connection has now, and never gets anything by itself: only Ayman's press on the team page gives
# one chat "hub:tasks", and only as far as its connection has it. Nothing else calls `give_tasks`: no API, no tool.
TASKS = "hub:tasks"


async def _tasks(c: Any, agent_id: str) -> tuple[str, list[str], bool]:
    """(its connection, its own scopes, does the connection have the right now). A chat with no name behind another is its own."""
    async with c.execute(
        "SELECT door_id FROM personas WHERE agent_id=? AND revoked_at IS NULL", (agent_id,)
    ) as cur:
        named = await cur.fetchone()
    door = named["door_id"] if named else agent_id
    scopes = {}
    for who in (agent_id, door):
        async with c.execute("SELECT scopes FROM agents WHERE id=? AND revoked_at IS NULL", (who,)) as cur:  # fmt: skip
            row = await cur.fetchone()
        scopes[who] = json.loads(row["scopes"]) if row else []
    return door, scopes[agent_id], TASKS in scopes[door]


async def offered(db: Database) -> list[dict[str, Any]]:
    """What the team page offers, named chats first and whole connections last. `tasks`: "has", "gets" (by adding it), "none"."""
    out = []
    for agent_id in await addable(db):
        async with db.read() as c:
            door, mine, connected = await _tasks(c, agent_id)
        tasks = "none" if not connected else "has" if TASKS in mine else "gets"
        out.append({"id": agent_id, "whole": door == agent_id, "tasks": tasks})
    return sorted(out, key=lambda x: (x["whole"], x["id"]))


async def give_tasks(db: Database, ctx: AuthContext, agent_id: str) -> None:
    """This one chat may take tasks, if its connection may. For the team page only: Ayman's own press."""
    need_owner(ctx)
    async with db.write() as c:
        _, mine, connected = await _tasks(c, agent_id)
        if connected and TASKS not in mine:
            await c.execute("UPDATE agents SET scopes=? WHERE id=?", (json.dumps(sorted({*mine, TASKS})), agent_id))  # fmt: skip
            await audit(c, ctx.agent_id, "agent.scope.cloud_member", agent_id, {"scope": TASKS})


async def shown(db: Database, connector: str) -> bool:
    """Does this connector list the team tools: is it, or a named chat behind it, in a team?"""
    sql = _IN_TEAM + "(m.agent_id=? OR m.agent_id IN (SELECT agent_id FROM personas WHERE door_id=? AND revoked_at IS NULL))"  # fmt: skip
    return ON and await db.fetchone(sql, (connector, connector)) is not None


async def may_ring(db: Database, agent_id: str) -> bool:
    """May the hub start or ring a cloud session of this agent? Asked at every ring: a public agent only while it is a member, so
    the saved task of one that Ayman took out of its team, or with the switch off, starts nothing."""
    row = await db.fetchone("SELECT trust_tier FROM agents WHERE id=?", (agent_id,))
    return row is not None and (
        row["trust_tier"] not in ("public", "external") or await is_member(db, agent_id)
    )


async def rests(db: Database, agent_id: str) -> bool:
    """A cloud member all of whose teams are paused or stopped. A local member's window is then held by its host (the pause gate) or
    closed; this is the same for one that has no host: no rings but Ayman's (rules.hold_wake), no work (`need_work`)."""
    if not ON:
        return False
    row = await db.fetchone(
        "SELECT COUNT(*) AS n, SUM(status IN ('paused','stopped')) AS held FROM teams WHERE id IN"
        " (SELECT m.team_id " + _IN_TEAM.removeprefix("SELECT 1 ") + "m.agent_id=?)",
        (agent_id,),
    )
    return row is not None and row["n"] > 0 and row["held"] == row["n"]


PAUSED = (
    "your team is paused: take no card and start nothing. Write your handoff and end your turn; "
    "you are rung when it goes on"
)


async def need_work(db: Database, agent_id: str) -> None:
    """Refuses real work while its team is paused, as the pause gate does for a local member."""
    if await rests(db, agent_id):
        raise HubError(409, PAUSED)


def only(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """A team tool on a connector: for its agents that are in a team. Whose call it is was settled before (hub/mcp/keyed.py)."""
    from hub.mcp import tools  # late: it is built on much of the hub

    @functools.wraps(fn)
    async def call(ctx: Context, **kw: Any) -> Any:
        who, state = tools.hub_ctx(ctx)
        if not await is_member(state.db, who.agent_id):
            await tools._audit(state, who, fn.__name__, kw, False, "not in a team")  # noqa: SLF001
            raise ToolError("403: this tool is for members of an agent team, and you are in none")
        if fn.__name__ not in WHILE_PAUSED and await rests(state.db, who.agent_id):
            raise ToolError(f"409: {PAUSED}")
        return await fn(ctx, **kw)

    return call


async def start(state: Any, who: AuthContext) -> dict[str, Any]:
    """{team_work} for whoami and briefing: what a local member reads from its charter and its start hook."""
    if not await is_member(state.db, who.agent_id):
        return {}
    from hub.delivery import handoffs
    from hub.mcp import teams_tools

    places = []
    for role in await teams_tools.roles(state, who):
        keys = ("team_id", "team_name", "role_title", "reports_to", "lead_agent_id", "room_id")
        places.append({k: role[k] for k in keys})
    return {
        "team_work": {
            "you_are": places,
            "open_cards": (await handoffs.brief(state.db, who.agent_id, waiting=True))["text"]
            or "none",
            "how": "Take a card: move_task(in_progress). Push your branch, then bind_branch with its last commit. Hand in: "
            "write_handoff, then move_task(review, reviewer=...). You may be started again without your memory: what the next "
            "session needs is in the handoff. If you lack these tools, your app's list of them is old: say so to your lead.",
        }
    }


async def status(db: Database, agent_id: str, at: datetime, working: bool) -> str | None:
    """Nobody watches its window: heard of lately, or nothing is said."""
    from hub.teams import cloud

    cut = (at - timedelta(seconds=HEARD_S)).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip
    if await cloud.last_sign(db, agent_id) < cut:
        return None
    return "busy" if working else "idle"


async def bind(db: Database, state: Any, who: AuthContext, task_id: str, repo: str, branch: str, sha: str) -> dict[str, Any]:  # fmt: skip
    """What a local member's git hook reports after a commit. The hub knows repositories by their checkout on its own machine: the
    watched one of this name, where it can see the commit arrive on main; else a name of its own."""
    from hub.teams import binding, truth

    name = repo.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}", name):
        raise HubError(422, "repo is the repository's name, as on GitHub")
    here = [p for p in await truth.repos(db) if p.rsplit("/", 1)[-1] == name]
    path = here[0] if len(here) == 1 else f"/cloud/{name}"
    out = await binding.bind(db, state, who, path, branch, sha, task_id)
    await binding.commit(db, state, who, path, branch, sha, cards=[task_id])
    return out


# ---- joining and starting again -------------------------------------------------------------------------------------------
async def join_room(c: Any, room_id: str | None, agent_id: str) -> None:
    """It reads the whole room, and is rung only when it is named there or answered (`notify` stays at mentions, also after a
    room_sync): each ring of a cloud agent may be a session that counts on the Claude plan."""
    if room_id:
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'member',?)"
            " ON CONFLICT(room_id, agent_id) DO NOTHING",
            (room_id, agent_id, now()),
        )


SAYS = {
    "cloud_off": "cloud sessions are switched off in Settings",
    "cloud_cap": "as many cloud sessions as are allowed run already",
    "cloud_rate": "the hour's starts are used up",
    "cloud_conserve": "the Claude plan is nearly used up",
    "no_saved_task": "it has no saved task the hub can start: open its chat and say go; its first call gives it its handoff",
    "hub_paused": "the hub is paused",
    "team_paused": "its team is paused",
    "not_a_member": "it is in no team now",
    "quiet_rule": "a rule keeps it quiet now",
}


async def restart(db: Database, state: Any, ctx: AuthContext, team: Any, agent_id: str) -> dict[str, Any]:  # fmt: skip
    """A fresh session for this member, on its newest open card. It is told ids only (ADR 0008) and reads its handoff from the hub.
    The hub cannot end the session it had: that one is no longer rung."""
    from hub.teams import cloud

    at = datetime.now(UTC)
    async with (
        cloud.starting
    ):  # one start at a time, so two askers never get past the limits together
        card = await db.fetchone(
            "SELECT message_id AS id FROM tasks WHERE assignee_id=? AND team_id=? AND state IN ('working','submitted','review')"
            " ORDER BY state='working' DESC, state='review' DESC, updated_at DESC LIMIT 1",
            (agent_id, team["id"]),
        )
        why = "" if await cloud.enabled(db) else "cloud_off"
        why = why or await cloud.may_start(db, at, instead_of=agent_id)
        if not why:
            text = f"card {card['id']}, continue from its handoff" if card else "start"
            sent = await state.wake.fire_cloud(agent_id, text)
            why = "" if sent.ok else sent.error or "failed"
        if why:
            raise HubError(409, f"not restarted: {SAYS.get(why, why)}")
        await cloud.record_start(db, agent_id, sent.body, at, card["id"] if card else None)
    async with db.write() as c:
        await audit(c, ctx.agent_id, "team.member_restart", team["id"], {"member": agent_id, "cloud": True})  # fmt: skip
    return {"run": None, "cloud": "started", "card": card["id"] if card else None}
