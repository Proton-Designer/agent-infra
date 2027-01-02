"""A member moved to another team, and a retired member or team brought back. The identity stays the same agent row, so its
name, messages and history stay with it. All of it is the owner's alone: it changes who is in which team."""

from __future__ import annotations

from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import tasks as dtasks
from hub.rooms.errors import HubError
from hub.rules import guard as rule_locks
from hub.teams import cloud_members, identities, provision
from hub.teams import common as cm
from hub.teams import service as teams
from hub.trust import service as trust

_RUNS = ("archive", "delete")


async def _active_ids(c: Any, team_id: str) -> set[str]:
    async with c.execute(
        "SELECT agent_id FROM team_members WHERE team_id=? AND removed_at IS NULL", (team_id,)
    ) as cur:
        return {r["agent_id"] for r in await cur.fetchall()}


def _owner_only(ctx: AuthContext) -> None:
    if not cm.is_owner(ctx):
        raise HubError(403, "only the owner moves an agent or brings one back")


def _mine(team: Any) -> None:
    if team["mode"] == "adopted":
        raise HubError(
            422,
            f"{team['name']} runs on its own: its members are not started or stopped by the hub",
        )


async def _idle(db: Database, team: Any) -> None:
    async with db.write() as c:
        run = await provision.open_run(c, team["id"])
    if run is not None and run["action"] in _RUNS:
        raise HubError(409, f"{team['name']} is being archived: wait for it to finish")
    if run is not None and run["action"] in ("member_stop", "member_resume"):
        raise HubError(
            409, f"{team['name']} is stopping or resuming a member: wait for it to finish"
        )


async def _rename(c: Any, agent_id: str, title: str, old: str, new: str) -> None:
    """The shown name follows the team, only where it is the provisioner's own "<title> (<team>)"."""
    await c.execute(
        "UPDATE agents SET display_name=? WHERE id=? AND display_name=?",
        (f"{title} ({new})", agent_id, f"{title} ({old})"),
    )


async def move_member(
    db: Database,
    state: Any,
    ctx: AuthContext,
    from_ref: str,
    agent_id: str,
    to_ref: str,
    parent_agent_id: str | None = None,
) -> dict[str, Any]:
    """Out of one team and into another. The host ends its window in the old team and starts it in the new one with the token it
    already holds. A lead goes only when it is alone in its team, which is then archived."""
    _owner_only(ctx)
    old = await cm.visible_team(db, ctx, from_ref)
    new = await cm.visible_team(db, ctx, to_ref)
    if old["id"] == new["id"]:
        raise HubError(422, "it is in that team already")
    for team in (old, new):
        _mine(team)
        if team["status"] == "archived":
            raise HubError(409, f"{team['name']} is archived: bring it back first")
        await _idle(db, team)
    if old["host"] != new["host"]:
        raise HubError(422, f"both teams must run on the same machine ({old['host']})")
    me = await cm.member_of(db, old["id"], agent_id)
    if me is None:
        raise HubError(404, "member not found")
    alone = len(await teams._active(db, old["id"])) == 1
    if agent_id == old["lead_agent_id"] and not alone:
        raise HubError(409, f"it leads {old['name']}: give the team another lead first")
    there = await teams._active(db, new["id"])
    if len(there) >= teams.HOST_MAX_MEMBERS:
        raise HubError(422, f"A team has at most {teams.HOST_MAX_MEMBERS} agents.")
    parent = parent_agent_id or new["lead_agent_id"]
    if parent not in {r["agent_id"] for r in there}:
        raise HubError(422, f"who it reports to must be a member of {new['name']}")
    if await cloud_members.is_cloud(db, parent):
        raise HubError(422, f"{cloud_members.NO_REPORTS}: pick who else it reports to")
    chat = me["cloud_ok"] and await cloud_members.is_cloud(
        db, agent_id
    )  # Ayman's word goes with it
    role = "engineer" if me["role_key"] == "lead" else me["role_key"]
    stopped = agent_id in await teams.stopped_members(db, old["id"])  # Ayman's stop goes with it
    ts = now()
    async with rule_locks.guarded_write(db, ctx, old["id"], f"moving {agent_id}") as c:
        here = await _active_ids(c, old["id"])  # two presses at once: the second finds it gone
        if agent_id not in here:
            raise HubError(409, f"it has just left {old['name']}")
        if alone and len(here) > 1:
            raise HubError(409, f"{old['name']} has just got another member: press again")
        await dtasks.release(c, agent_id, ts, old["id"])
        await c.execute(
            "UPDATE team_members SET parent_agent_id=? WHERE team_id=? AND parent_agent_id=? AND removed_at IS NULL",
            (me["parent_agent_id"], old["id"], agent_id),
        )
        await c.execute(
            "UPDATE team_members SET removed_at=? WHERE team_id=? AND agent_id=?",
            (ts, old["id"], agent_id),
        )
        await c.execute(
            "DELETE FROM team_member_state WHERE team_id=? AND agent_id=?", (old["id"], agent_id)
        )
        if old["room_id"]:
            await c.execute(
                "DELETE FROM members WHERE room_id=? AND agent_id=? AND role!='owner'",
                (old["room_id"], agent_id),
            )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, role_key, parent_agent_id, model, effort, position, added_at,"
            " managed, cloud_ok) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(team_id, agent_id) DO UPDATE SET role_title=excluded.role_title,"
            " role_key=excluded.role_key, parent_agent_id=excluded.parent_agent_id, model=excluded.model, effort=excluded.effort,"
            " position=excluded.position, added_at=excluded.added_at, removed_at=NULL, cloud_ok=excluded.cloud_ok",
            (new["id"], agent_id, me["role_title"], role, parent, me["model"], me["effort"],
             1 + max((r["position"] for r in there), default=0), ts, 0, me["cloud_ok"]),
        )  # fmt: skip
        if chat:  # no host joins it to the room: it has no window there
            await cloud_members.join_room(c, new["room_id"], agent_id)
        if role != me["role_key"]:
            await identities.rescope(c, ctx.agent_id, agent_id, role)
        await _rename(c, agent_id, me["role_title"], old["name"], new["name"])
        runs = []
        if alone:
            # nobody is left: the host takes the empty team down (a team it never made is archived at once)
            await c.execute(
                "UPDATE teams SET status='archived', updated_at=? WHERE id=?", (ts, old["id"])
            )
            await c.execute(
                "UPDATE rooms SET archived_at=? WHERE id=? AND archived_at IS NULL",
                (ts, old["room_id"]),
            )
            runs.append((old, await provision.create_run(c, old["id"], "archive", ctx.agent_id)))
        else:
            runs.append((old, await provision.create_run(c, old["id"], "edit", ctx.agent_id)))
        came = {"arrived": agent_id, "stopped": stopped}
        runs.append((new, await provision.create_run(c, new["id"], "edit", ctx.agent_id, came)))
        await audit(
            c,
            ctx.agent_id,
            "team.member.move",
            new["id"],
            {"agent": agent_id, "from": old["id"]},
        )
    for team, run in runs:
        await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
        await provision.announce_run(state, db, run, team["host"])
    await teams._say(db, state, new, f"{me['role_title']} came over from {old['name']}.")
    if not alone:
        await teams._say(db, state, old, f"{me['role_title']} moved to {new['name']}.")
    return {"agent_id": agent_id, "from": old["id"], "to": new["id"], "archived": alone}


async def moved_away(db: Database, agent_id: str) -> bool:
    """A host that still retires this agent from the team it left must not revoke it: it is a member somewhere else now."""
    async with db.write() as c:
        async with c.execute(
            "SELECT m.team_id FROM team_members m JOIN teams t ON t.id=m.team_id AND t.status!='archived'"
            " WHERE m.agent_id=? AND m.removed_at IS NULL AND EXISTS (SELECT 1 FROM team_members o"
            " WHERE o.agent_id=m.agent_id AND o.team_id!=m.team_id AND o.removed_at IS NOT NULL)",
            (agent_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return False
        run = await provision.open_run(c, row["team_id"])
    return run is None or run["action"] not in _RUNS


async def retired(db: Database, team_id: str) -> list[dict[str, Any]]:
    """Who was retired from this team and is nowhere now, newest first: what "Bring back" offers."""
    rows = await db.fetchall(
        "SELECT m.agent_id, m.role_title FROM team_members m WHERE m.team_id=? AND m.removed_at IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM team_members o WHERE o.agent_id=m.agent_id AND o.removed_at IS NULL)"
        " ORDER BY m.removed_at DESC LIMIT 10",
        (team_id,),
    )
    return [dict(r) for r in rows]


async def _wake_identity(c: Any, agent_id: str, by: str) -> None:
    """A retired identity may be given a token again: the host rotates it when it starts the member. Old tokens stay dead, and
    it does not come back as one who may speak for the owner: that is a new choice. Only a member a host runs: a chat's
    connection that was revoked stays revoked."""
    await c.execute(
        "UPDATE agents SET revoked_at=NULL WHERE id=? AND trust_tier='local'", (agent_id,)
    )
    await trust.drop_speaker(c, agent_id, by)


async def bring_back_member(
    db: Database, state: Any, ctx: AuthContext, ref: str, agent_id: str
) -> dict[str, Any]:
    _owner_only(ctx)
    team = await cm.visible_team(db, ctx, ref)
    _mine(team)
    if team["status"] == "archived":
        raise HubError(409, f"{team['name']} is archived: bring the team back")
    await _idle(db, team)
    me = await db.fetchone(
        "SELECT * FROM team_members WHERE team_id=? AND agent_id=? AND removed_at IS NOT NULL",
        (team["id"], agent_id),
    )
    if me is None:
        raise HubError(404, "nobody of that name was retired from this team")
    if await teams._in_a_team(db, [agent_id]):
        raise HubError(409, "it is in another team now: move it instead")
    here = await teams._active(db, team["id"])
    if len(here) >= teams.HOST_MAX_MEMBERS:
        raise HubError(422, f"A team has at most {teams.HOST_MAX_MEMBERS} agents.")
    parent = me["parent_agent_id"]
    if parent not in {r["agent_id"] for r in here}:
        parent = team["lead_agent_id"]
    chat = me["cloud_ok"] and await cloud_members.is_cloud(db, agent_id)
    async with rule_locks.guarded_write(db, ctx, team["id"], f"bringing back {agent_id}") as c:
        got = await c.execute(
            "UPDATE team_members SET removed_at=NULL, parent_agent_id=? WHERE team_id=? AND agent_id=? AND removed_at IS NOT"
            " NULL AND NOT EXISTS (SELECT 1 FROM team_members o WHERE o.agent_id=? AND o.removed_at IS NULL)",
            (parent, team["id"], agent_id, agent_id),
        )
        if got.rowcount != 1:
            raise HubError(409, "it has just been brought back")
        await _wake_identity(c, agent_id, ctx.agent_id)
        if chat:
            await cloud_members.join_room(c, team["room_id"], agent_id)
        came = {"arrived": agent_id, "stopped": False}  # brought back to work
        run = await provision.create_run(c, team["id"], "edit", ctx.agent_id, came)
        await audit(c, ctx.agent_id, "team.member.back", team["id"], {"agent": agent_id})
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    await provision.announce_run(state, db, run, team["host"])
    await teams._say(db, state, team, f"{me['role_title']} is back.")
    return {"agent_id": agent_id, "team": team["id"]}


async def bring_back_team(db: Database, state: Any, ctx: AuthContext, ref: str) -> dict[str, Any]:
    """An archived team, with the members it had when it was archived. The host makes it again in the same folder."""
    _owner_only(ctx)
    team = await cm.visible_team(db, ctx, ref)
    if team["status"] != "archived":
        raise HubError(409, "this team is not archived")
    _mine(team)
    await _idle(db, team)
    if await db.fetchone(
        "SELECT 1 FROM teams WHERE lower(name)=lower(?) AND status!='archived'", (team["name"],)
    ):
        raise HubError(409, "a team with this name exists")
    rows = await db.fetchall(
        "SELECT * FROM team_members WHERE team_id=? AND removed_at="
        "(SELECT MAX(removed_at) FROM team_members WHERE team_id=?)",
        (team["id"], team["id"]),
    )
    ids = [r["agent_id"] for r in rows]
    if team["lead_agent_id"] not in ids:
        raise HubError(409, "its lead has left it: make a new team instead")
    if other := await teams._in_a_team(db, ids):
        raise HubError(409, f"{other} is in another team now")
    chats = [r["agent_id"] for r in rows if r["cloud_ok"] and await cloud_members.is_cloud(db, r["agent_id"])]  # fmt: skip
    ts = now()
    async with rule_locks.guarded_write(db, ctx, team["id"], "bringing the team back") as c:
        got = await c.execute(
            "UPDATE teams SET status='provisioning', updated_at=? WHERE id=? AND status='archived'",
            (ts, team["id"]),
        )
        if got.rowcount != 1:
            raise HubError(409, "it has just been brought back")
        for r in rows:
            await _wake_identity(c, r["agent_id"], ctx.agent_id)
            await c.execute(
                "UPDATE team_members SET removed_at=NULL WHERE team_id=? AND agent_id=?",
                (team["id"], r["agent_id"]),
            )
        await c.execute("UPDATE rooms SET archived_at=NULL WHERE id=?", (team["room_id"],))
        for chat in chats:
            await cloud_members.join_room(c, team["room_id"], chat)
        run = await provision.create_run(c, team["id"], "create", ctx.agent_id)
        await audit(c, ctx.agent_id, "team.back", team["id"], {"members": len(rows)})
    await cm.emit(state, db, "team.updated", {"team_id": team["id"]}, team["id"])
    await provision.announce_run(state, db, run, team["host"])
    return {"team": team["id"], "members": ids}
