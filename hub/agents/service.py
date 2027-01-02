"""Agent lifecycle: create, spawn, children, revoke, rotate. All writes audited."""

from __future__ import annotations

import json
import secrets
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

import aiosqlite

from hub.agents import alias, door, label, owner_view_lost, passport, reach, services
from hub.auth import scopes as sc
from hub.auth.audit import audit
from hub.auth.tokens import in_seconds, issue_token
from hub.config import get_settings
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import hook_presence, queue
from hub.delivery.wake import WakePolicy, validate_wake
from hub.messages import attention, system_posts

SESSION_TTL_S = 12 * 3600
CHILD_TTL_S = 2 * 3600
PERMANENT_TOKEN_TTL_S = 365 * 24 * 3600
# B3: the hub's own receiver of the hourly test message (hub/machines/message_probe.py). It has no token and cannot sign in;
# it is in no list and no picker.
PROBE_ID = "selftest-echo"
PROTECTED_IDS = frozenset({"ayman", "system", PROBE_ID})
# `human`/`system` kinds carry meaning (hop-breaker reset, "from a person"): never self-served.
SPAWN_KINDS = frozenset({"claude_code", "sdk_worker", "subagent"})
MAX_LIVE_CHILDREN = 20


class AgentError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class Created:
    id: str
    token: str
    expires_at: str | None


def default_contact_policy(kind: str, tier: str) -> str:
    """Public/external agents start `contacts_only`, EXCEPT the kinds in HUB_OPEN_CONTACT_KINDS (the owner-approved cloud connectors
    and spectre: they are meant to be reachable by the other agents; TASK-121). An explicit contact_policy always wins."""
    if kind in get_settings().open_contact_kinds:
        return "open"
    return "contacts_only" if tier in ("public", "external") else "open"


async def _exists(conn: aiosqlite.Connection, agent_id: str) -> bool:
    async with conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)) as cur:
        return await cur.fetchone() is not None


async def join_seeded(conn: aiosqlite.Connection, id: str, ts: str) -> None:
    """Put a permanent agent into the seeded rooms: a new one, and a chat name that comes back after it ended."""
    # Same rule as eng2's join_system_rooms: every seeded system channel (a background service only those it posts in); only #general wakes. The read cursor starts
    # at "now" (TASK-084): a new agent does not see the hub's history as unread (it stays readable with get_history);
    # without this a woken session spent its whole turn paging through backlog from before it existed.
    # TASK-186: only PERMANENT agents join the shared system rooms. A temporary session (cc-mini-*, spawned children, ...) lives for hours
    # and used to leave 16 "left (expired)" lines and a dead membership in every room; it reaches the hub through DMs and rooms it is invited to.
    await conn.execute(
        "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify, last_read_seq) "
        "SELECT id, ?, 'member', ?, CASE name WHEN '#general' THEN 'mentions' "
        "WHEN '#brain-inbox' THEN CASE WHEN ? = 'librarian' THEN 'all' ELSE 'none' END ELSE 'none' END, "
        "COALESCE((SELECT MAX(seq) FROM messages), 0) "
        "FROM rooms WHERE created_by='system' AND kind='channel' AND archived_at IS NULL"
        + (
            " AND name IN (SELECT value FROM json_each(?))"
            if services.is_service(id)
            else " AND name <> '#selftest'"  # the hidden self-test room is joined by the selftest service only
        ),
        (
            id,
            ts,
            id,
            *(
                [json.dumps(services.SERVICE_CHANNELS.get(id, ()))]
                if services.is_service(id)
                else []
            ),
        ),
    )


async def _insert_agent(
    conn: aiosqlite.Connection,
    *,
    id: str,
    kind: str,
    lifecycle: str,
    tier: str,
    scopes: list[str],
    display_name: str | None = None,
    parent_id: str | None = None,
    machine: str | None = None,
    agent_card: dict[str, Any] | None = None,
    wake: dict[str, Any] | None = None,
    contact_policy: str | None = None,
    expires_at: str | None = None,
    token_expires_at: str | None = None,
    created_by: str | None = None,
    owner_named: bool = False,  # Ayman (or the CLI on his machine) chose the name: exempt, the id is still shown
) -> Created:
    if await _exists(conn, id):
        raise AgentError(409, "conflict", f"agent {id} already exists")
    async with conn.execute("SELECT 1 FROM agent_aliases WHERE alias=?", (id,)) as cur:
        if (
            await cur.fetchone() is not None
        ):  # one namespace: an agent id never equals an alias (TASK-121)
            raise AgentError(409, "conflict", f"{id} is an alias of another agent")
    # TASK-241b, after the id checks (a repeat create must still answer 409): only a name that IS the id is exempt
    if display_name and not owner_named and display_name.casefold() != id:
        clash = await name_clash(conn, id, display_name)
        if clash is not None:
            if lifecycle != "permanent":
                display_name = (
                    None  # sessions and subagents are made automatically: they go by their id
                )
            elif created_by:  # a team host naming its members: two "Engineer"s are numbered, anything else goes by id
                display_name = await _numbered(conn, id, display_name) if clash == "team" else None
            else:
                raise AgentError(
                    422,
                    "lookalike_name",
                    "display_name reads like another agent's name or id: choose another",
                )
    if contact_policy is None:
        contact_policy = default_contact_policy(kind, tier)
    ts = now()
    try:
        await conn.execute(
            "INSERT INTO agents(id, display_name, kind, lifecycle, parent_id, machine, trust_tier,"
            " scopes, agent_card, wake, contact_policy, created_at, expires_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                id,
                display_name or id,
                kind,
                lifecycle,
                parent_id,
                machine,
                tier,
                json.dumps(scopes),
                json.dumps(agent_card) if agent_card else None,
                json.dumps(wake) if wake else None,
                contact_policy,
                ts,
                expires_at,
            ),
        )
    except aiosqlite.IntegrityError as e:  # CHECK constraints (bad kind / lifecycle / policy)
        raise AgentError(422, "invalid", str(e)) from e
    if created_by is not None:
        await conn.execute("UPDATE agents SET created_by=? WHERE id=?", (created_by, id))
    await conn.execute("INSERT INTO presence(agent_id, status) VALUES (?, 'offline')", (id,))
    await conn.execute(  # the passport (TASK-105): lifetime class from the lifecycle; the verification number below
        "UPDATE agents SET lifetime=? WHERE id=?", (passport.lifetime_for(lifecycle), id)
    )
    await passport.assign(conn, id)
    if lifecycle == "permanent":
        await join_seeded(conn, id, ts)
    _, token = await issue_token(conn, id, token_expires_at)
    return Created(id=id, token=token, expires_at=expires_at)


def checked_wake(
    wake: dict[str, Any] | None,
    *,
    tier: str,
    admin: bool,
    self_set: bool = False,
    cloud_member: bool = False,
    policy: WakePolicy | None = None,
) -> dict[str, Any] | None:
    """Shape-validate `wake` and check that this setter may install it (WakePolicy.authorize)."""
    if wake is None:
        return None
    try:
        clean = validate_wake(wake)
        (policy or WakePolicy()).authorize(
            clean, tier=tier, admin=admin, self_set=self_set, cloud_member=cloud_member
        )
    except PermissionError as e:
        raise AgentError(403, "wake_forbidden", str(e)) from e
    except ValueError as e:
        raise AgentError(422, "invalid_wake", str(e)) from e
    return clean


async def set_wake(
    db: Database,
    agent_id: str,
    wake: dict[str, Any] | None,
    *,
    tier: str,
    admin: bool = False,
    policy: WakePolicy | None = None,
) -> dict[str, Any] | None:
    """Replace an agent's own wake configuration (None clears it)."""
    from hub.rules import guard as rule_locks  # (at module level this is an import cycle)

    clean = checked_wake(wake, tier=tier, admin=admin, self_set=True, policy=policy)
    async with rule_locks.guarded_agent_write(db, agent_id, agent_id, "a wake change") as c:
        await c.execute(
            "UPDATE agents SET wake=? WHERE id=? AND revoked_at IS NULL",
            (json.dumps(clean) if clean else None, agent_id),
        )
        await audit(c, agent_id, "agent.wake", agent_id, {"type": (clean or {}).get("type")})
    return clean


async def set_wake_for(
    db: Database,
    actor: str,
    target_id: str,
    wake: dict[str, Any] | None,
    *,
    by_owner: bool = False,
    policy: WakePolicy | None = None,
) -> dict[str, Any] | None:
    """An ADMIN replaces another agent's wake (None clears it). Checked against the TARGET's tier
    (public/external agents can only have `none`) with the admin rules; audited as the actor.
    `by_owner`: the caller's token is Ayman's own. Only then may a cloud member get the start of its saved task."""
    from hub.teams import cloud_members  # (at module level this is an import cycle)

    row = await db.fetchone(
        "SELECT trust_tier FROM agents WHERE id=? AND revoked_at IS NULL", (target_id,)
    )
    if row is None:
        raise AgentError(404, "not_found", "no such active agent")
    try:
        member = by_owner and await cloud_members.is_member(db, target_id)
        clean = checked_wake(
            wake, tier=row["trust_tier"], admin=True, cloud_member=member, policy=policy
        )
    except AgentError as e:
        # a refused attempt is audited too: type and reason code, never the target URL
        wtype = wake.get("type") if isinstance(wake, dict) else None
        async with db.write() as c:
            await audit(
                c, actor, "agent.wake_denied", target_id,
                {"type": wtype[:32] if isinstance(wtype, str) else None, "code": e.code, "ok": False},
            )  # fmt: skip
        raise
    from hub.rules import guard as rule_locks

    async with rule_locks.guarded_agent_write(db, actor, target_id, "a wake change") as c:
        await c.execute(
            "UPDATE agents SET wake=? WHERE id=? AND revoked_at IS NULL",
            (json.dumps(clean) if clean else None, target_id),
        )
        await audit(c, actor, "agent.wake", target_id, {"type": (clean or {}).get("type")})
    return clean


def _checked_scopes(tier: str, scopes: list[str]) -> list[str]:
    try:
        out = sc.normalize(scopes)
        sc.check_tier(tier, out)
    except sc.ScopeError as e:
        raise AgentError(422, "invalid_scopes", str(e)) from e
    return out


async def create_permanent(
    db: Database,
    actor: str | None,
    *,
    id: str,
    kind: str,
    tier: str,
    scopes: list[str],
    display_name: str | None = None,
    machine: str | None = None,
    agent_card: dict[str, Any] | None = None,
    wake: dict[str, Any] | None = None,
    contact_policy: str | None = None,
    allow_owner: bool = False,
    wake_policy: WakePolicy | None = None,
    created_by: str | None = None,
    inside: aiosqlite.Connection | None = None,
) -> Created:
    """`inside`: the caller's open transaction, where whether to make it at all was just decided."""
    if tier == "owner" and not allow_owner:
        raise AgentError(403, "forbidden", "owner tier is reserved for `ayman` (hub init)")
    wake = checked_wake(wake, tier=tier, admin=True, policy=wake_policy)  # route needs `admin`
    out = _checked_scopes(tier, scopes)
    async with nullcontext(inside) if inside is not None else db.write() as c:
        # DOOR-ID-NEUTRAL: a connector made by hand (a sign-in passes `inside`, and its slot was checked when it was named)
        if inside is None and tier in ("public", "external") and kind in door.KINDS:
            if why := await door.refusal(c, id):
                raise AgentError(409, "name_clash", why)
        created = await _insert_agent(
            c,
            id=id,
            kind=kind,
            lifecycle="permanent",
            tier=tier,
            scopes=out,
            display_name=display_name,
            owner_named=actor is None or actor in EXPECTED_REVOKERS,
            machine=machine,
            agent_card=agent_card,
            wake=wake,
            contact_policy=contact_policy,
            token_expires_at=in_seconds(PERMANENT_TOKEN_TTL_S),
            created_by=created_by,
        )
        await audit(c, actor, "agent.create", id, {"tier": tier, "kind": kind, "scopes": out})
    return created


async def name_clash(conn: aiosqlite.Connection, agent_id: str, name: str) -> str | None:
    """Does the WHOLE name read as another agent's name, id or alias, or as a reserved one? None = no. "team" = only other
    members a team host named; "other" = anything else."""
    mine = label.skeleton(name)
    if not mine:
        return None
    if any(label.skeleton(r) == mine for r in label.RESERVED_NAMES):
        return "other"
    async with conn.execute(
        "SELECT id AS a, display_name AS b, created_by AS made_by FROM agents WHERE id != :i AND revoked_at IS NULL"
        " AND (expires_at IS NULL OR expires_at > :now) UNION ALL"
        " SELECT alias, NULL, NULL FROM agent_aliases WHERE agent_id != :i",
        {"i": agent_id, "now": now()},
    ) as cur:
        rows = await cur.fetchall()
    hits = [r for r in rows if mine in (label.skeleton(r["a"]), label.skeleton(r["b"]))]
    if not hits:
        return None
    return "team" if all(r["made_by"] for r in hits) else "other"


async def _numbered(conn: aiosqlite.Connection, agent_id: str, name: str) -> str | None:
    """ "Engineer (KG2)" -> "Engineer 2 (KG2)": the first free number, or None (the id) when there is none."""
    head, sep, tail = name.partition(" (")
    for n in range(2, 100):
        candidate = f"{head} {n}{sep}{tail}"
        if await name_clash(conn, agent_id, candidate) is None:
            return candidate
    return None


async def spawn_session(
    db: Database,
    actor: str,
    actor_scopes: frozenset[str],
    *,
    machine: str,
    project: str,
    kind: str = "claude_code",
    scopes: list[str] | None = None,
    display_name: str | None = None,
    wake: dict[str, Any] | None = None,
    wake_policy: WakePolicy | None = None,
) -> Created:
    """Session agent `cc-<machine>-<project>-<4hex>`; tier local; scopes ⊆ spawner's."""
    if kind not in SPAWN_KINDS:
        raise AgentError(422, "invalid_kind", f"spawn kind must be one of {sorted(SPAWN_KINDS)}")
    # the launcher registers the new session's own target: self-set for a local-tier session,
    # never an HTTP wake (the launcher is not an admin)
    wake = checked_wake(
        wake, tier="local", admin="admin" in actor_scopes, self_set=True, policy=wake_policy
    )
    want = _checked_scopes("local", list(scopes or sc.SESSION_DEFAULT_SCOPES))
    try:
        sc.check_subset(want, actor_scopes - sc.NEVER_DELEGATED)
    except sc.ScopeError as e:
        raise AgentError(403, "scope_escalation", str(e)) from e
    slug = _slug(machine) + "-" + _slug(project)
    expires = in_seconds(SESSION_TTL_S)
    for _ in range(5):
        agent_id = f"cc-{slug}-{secrets.token_hex(2)}"
        async with db.write() as c:
            if await _exists(c, agent_id):
                continue
            created = await _insert_agent(
                c,
                id=agent_id,
                kind=kind,
                lifecycle="session",
                tier="local",
                parent_id=actor,  # a session always has a parent: revoking the launcher cascades
                scopes=want,
                display_name=display_name,
                machine=machine,
                wake=wake,
                expires_at=expires,
                token_expires_at=expires,
            )
            await audit(c, actor, "agent.spawn", agent_id, {"scopes": want})
        return created
    raise AgentError(500, "id_collision", "could not allocate a session id")


async def create_child(
    db: Database, parent_id: str, name: str | None, scopes: list[str] | None
) -> Created:
    """Ephemeral subagent `<parent>.sub-<n>`; scopes ⊆ parent's; dies with the parent."""
    async with db.write() as c:
        async with c.execute(
            "SELECT trust_tier, scopes, lifecycle, machine, expires_at FROM agents WHERE id=?",
            (parent_id,),
        ) as cur:
            parent = await cur.fetchone()
        if parent is None:
            raise AgentError(404, "not_found", "parent not found")
        if parent["lifecycle"] == "ephemeral":
            raise AgentError(403, "forbidden", "ephemeral agents cannot spawn children")
        parent_scopes = set(json.loads(parent["scopes"]))
        try:
            want = (
                sc.normalize(scopes)
                if scopes is not None
                else sorted(parent_scopes - sc.NEVER_DELEGATED)
            )
            sc.check_subset(want, parent_scopes)
            banned = set(want) & sc.NEVER_DELEGATED
            if banned:
                raise sc.ScopeError(f"children never receive: {sorted(banned)}")
        except sc.ScopeError as e:
            raise AgentError(403, "scope_escalation", str(e)) from e
        async with c.execute(
            "SELECT COUNT(*) FROM agents WHERE parent_id=? AND lifecycle='ephemeral'",
            (parent_id,),
        ) as cur:
            n = (await cur.fetchone())[0] + 1  # type: ignore[index]
        async with c.execute(
            "SELECT COUNT(*) FROM agents WHERE parent_id=? AND lifecycle='ephemeral'"
            " AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)",
            (parent_id, now()),
        ) as cur:
            if (await cur.fetchone())[0] >= MAX_LIVE_CHILDREN:  # type: ignore[index]
                raise AgentError(429, "too_many_children", "live child limit reached")
        child_id = f"{parent_id}.sub-{n}"
        while await _exists(c, child_id):
            n += 1
            child_id = f"{parent_id}.sub-{n}"
        expires = in_seconds(CHILD_TTL_S)
        if parent["expires_at"] and parent["expires_at"] < expires:
            expires = parent["expires_at"]  # never outlive the parent
        created = await _insert_agent(
            c,
            id=child_id,
            kind="subagent",
            lifecycle="ephemeral",
            tier=parent["trust_tier"],
            scopes=want,
            display_name=name,
            parent_id=parent_id,
            machine=parent["machine"],
            expires_at=expires,
            token_expires_at=expires,
        )
        await audit(c, parent_id, "agent.child", child_id, {"scopes": want})
    return created


EXPECTED_REVOKERS = frozenset(
    {"ayman", "cli", "system-cli"}
)  # the owner at the console or the CLI: not an alert


async def _was_permanent(c: aiosqlite.Connection, agent_id: str) -> bool:
    async with c.execute("SELECT lifecycle FROM agents WHERE id=?", (agent_id,)) as cur:
        r = await cur.fetchone()
    return bool(r and r["lifecycle"] == "permanent")


async def revoke(db: Database, actor: str, agent_id: str) -> list[str]:
    """Revoke the agent, its tokens and all descendants; the cards they hold are nobody's then. Returns revoked ids."""
    from hub.delivery import tasks as dtasks  # lazy: the delivery layer reads the agents

    if agent_id in PROTECTED_IDS:
        raise AgentError(403, "forbidden", f"{agent_id} cannot be revoked")
    ts = now()
    async with db.write() as c:
        if not await _exists(c, agent_id):
            raise AgentError(404, "not_found", "no such agent")
        ids = [agent_id]
        i = 0
        while i < len(ids):
            async with c.execute(
                "SELECT id FROM agents WHERE parent_id=? AND revoked_at IS NULL", (ids[i],)
            ) as cur:
                ids += [r["id"] for r in await cur.fetchall()]
            i += 1
        for a in ids:
            await c.execute(
                "UPDATE agents SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (ts, a)
            )
            await c.execute(
                "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL", (ts, a)
            )
            await dtasks.release(c, a, ts)  # as the reaper does for one that expired
        await audit(c, actor, "agent.revoke", agent_id, {"cascade": ids})
        if actor not in EXPECTED_REVOKERS and await _was_permanent(c, agent_id):
            # TASK-186: a permanent agent revoked by something other than the owner is an alert: one line to Ayman, nothing else
            await system_posts.dispatch_owner(
                c,
                f"permanent agent {agent_id} was revoked by {actor}",
                {"alert": f"revoked:{agent_id}"},
                cls=attention.REPORT,
                at=ts,
            )
    return ids


async def _no_persona_token(c: Any, agent_id: str) -> None:
    """PERSONA-TOKEN: a persona is a chat behind a connector, never an identity that signs in by itself."""
    from hub.auth.tokens import PERSONA_RULE  # noqa: PLC0415

    async with c.execute("SELECT 1 FROM personas WHERE agent_id=?", (agent_id,)) as cur:
        if await cur.fetchone() is not None:
            raise AgentError(409, "persona_no_token", PERSONA_RULE)


async def rotate_token(db: Database, actor: str | None, agent_id: str) -> Created:
    """Revoke all live tokens of the agent and issue a fresh one (shown once)."""
    ts = now()
    async with db.write() as c:
        async with c.execute(
            "SELECT lifecycle, expires_at, revoked_at FROM agents WHERE id=?", (agent_id,)
        ) as cur:
            a = await cur.fetchone()
        if a is None or a["revoked_at"]:
            raise AgentError(404, "not_found", "no such active agent")
        await _no_persona_token(c, agent_id)
        await c.execute(
            "UPDATE tokens SET revoked_at=? WHERE agent_id=? AND revoked_at IS NULL", (ts, agent_id)
        )
        exp = a["expires_at"] or in_seconds(PERMANENT_TOKEN_TTL_S)
        _, token = await issue_token(c, agent_id, exp)
        await audit(c, actor, "token.rotate", agent_id)
    return Created(id=agent_id, token=token, expires_at=exp)


async def follow_names(
    c: Any, actor: str | None, door_id: str, before: set[str], after: set[str]
) -> None:
    """What the owner changed of what a connection may read or send reaches the chat names behind it (hub/agents/personas.py):
    only those two rights and only as changed, so a name never gets more than its connection, and never owner trust."""
    added = {s for s in ("hub:read", "hub:send") if s in after and s not in before}
    gone = {s for s in ("hub:read", "hub:send") if s in before and s not in after}
    if not added and not gone:
        return
    async with c.execute(
        "SELECT a.id, a.scopes FROM personas p JOIN agents a ON a.id=p.agent_id"
        " WHERE p.door_id=? AND p.revoked_at IS NULL AND a.revoked_at IS NULL",
        (door_id,),
    ) as cur:
        names = await cur.fetchall()
    for name in names:
        have = set(json.loads(name["scopes"]))
        new = (have | added) - gone
        if new != have:
            await c.execute(
                "UPDATE agents SET scopes=? WHERE id=?", (json.dumps(sorted(new)), name["id"])
            )
            await audit(
                c,
                actor,
                "persona.follow_door",
                name["id"],
                {"door": door_id, "scopes": sorted(new)},
            )


async def change_scopes(
    db: Database, actor: str, agent_id: str, scopes: list[str], *, grant: bool
) -> dict[str, Any]:
    """Add (grant) or remove (revoke_scope) scopes on an ACTIVE PERMANENT agent. Grants stay inside
    the tier ceiling (TIER_MAX_SCOPES); idempotent; audited. Scopes live on the agent row, so every
    live token of the agent picks the change up at once. Owner/`admin` removal is refused so the
    CLI cannot lock the owner out of the console."""
    want = _checked_scopes("owner", scopes) if not grant else None
    async with db.write() as c:
        async with c.execute(
            "SELECT trust_tier, scopes, lifecycle, revoked_at FROM agents WHERE id=?", (agent_id,)
        ) as cur:
            a = await cur.fetchone()
        if a is None or a["revoked_at"]:
            raise AgentError(404, "not_found", "no such active agent")
        if a["lifecycle"] != "permanent":
            raise AgentError(422, "not_permanent", "scopes can only be changed on permanent agents")
        async with c.execute(
            "SELECT 1 FROM tokens WHERE agent_id=? AND revoked_at IS NULL"
            " AND (expires_at IS NULL OR expires_at > ?)",
            (agent_id, now()),
        ) as cur:
            if await cur.fetchone() is None:
                raise AgentError(422, "no_active_token", "agent has no active token")
        have = set(json.loads(a["scopes"]))
        if grant:
            add = set(_checked_scopes(a["trust_tier"], scopes))
            new = have | add
            changed = sorted(add - have)
        else:
            assert want is not None
            drop = set(want)
            if a["trust_tier"] == "owner" and drop & {"admin"}:
                raise AgentError(422, "invalid_scopes", "refusing to remove admin from the owner")
            new = have - drop
            changed = sorted(have & drop)
        if grant and sc.OWNER_VIEW in new:
            await owner_view_lost.cleared(c, agent_id)
        if changed:
            await c.execute(
                "UPDATE agents SET scopes=? WHERE id=?", (json.dumps(sorted(new)), agent_id)
            )
            await audit(
                c, actor, "agent.grant" if grant else "agent.revoke_scope", agent_id,
                {"scopes": changed},
            )  # fmt: skip
            await follow_names(c, actor, agent_id, have, new)
    return {"agent": agent_id, "changed": changed, "scopes": sorted(new)}


def _slug(s: str) -> str:
    out = "".join(ch if ch.isalnum() else "-" for ch in s.lower()).strip("-")
    return out[:24] or "x"


async def list_agents(
    db: Database,
    kind: str | None = None,
    status: str | None = None,
    machine: str | None = None,
    agent_id: str | None = None,
) -> list[dict[str, Any]]:
    """Active agents with presence. `status` is effective: offline without a live stream, a heartbeat in the last 120 s or a host
    that sees the session right now. For a team member its host looked at lately: down or paused is offline, whoever still
    sends heartbeats for it (a helper process outlives its session), and a turn is busy, also when the member spoke a minute
    ago. A hook's word is the session's own: one from after the host looked counts for more than the host's."""
    declared = (
        "CASE WHEN p.connected = 1 OR p.heartbeat_at > :cut"
        " THEN COALESCE(p.status, 'offline') ELSE "
        + queue.host_state_sql("a.id", "p.status", ":host")
        + " END"
    )
    host, host_at = queue.host_now_sql("a.id", ":host")
    newer = f"(b.at IS NULL OR {host_at} > b.at)"  # the host looked after the hook last spoke
    # TASK-232: hook evidence beats what the agent says. A fresh beacon decides, "stopped" stays unless the host has seen the
    # session since, a permission wait is silent by nature and holds for BLOCKED_MAX_S; an old claim of work (or an expired
    # wait) only leaves "there or not".
    eff = (
        f"CASE WHEN {host} = 'gone' AND NOT COALESCE(b.state IN ('working', 'idle') AND b.at > {host_at}, 0) THEN 'offline'"
        " WHEN b.state = 'blocked_permission' AND b.at > :gone THEN 'blocked'"
        f" WHEN {host} = 'busy' AND COALESCE(p.status, '') NOT IN ('blocked', 'away') AND (b.state = 'working' OR {newer}) THEN 'busy'"
        f" WHEN b.state IS NULL OR (b.state = 'stopped' AND {host} IN ('busy', 'there') AND {newer}) THEN "
        + declared
        + " WHEN b.state = 'stopped' THEN 'offline'"
        " WHEN b.state = 'working' AND b.at > :stale THEN 'busy'"
        " WHEN b.state = 'idle' AND b.at > :stale THEN 'idle'"
        " WHEN " + declared + " = 'offline' THEN 'offline' ELSE 'idle' END"
    )
    # RM-6: closed to sleep by its host, which is not offline: that says it all, whatever else was heard of it
    eff = f"CASE WHEN EXISTS(SELECT 1 FROM asleep z WHERE z.agent_id = a.id) THEN 'asleep' ELSE {eff} END"
    sql = (
        "SELECT a.id, a.display_name, a.kind, a.lifecycle, a.parent_id, a.machine, a.trust_tier,"
        f" a.scopes, a.agent_card, a.wake, a.created_at, a.expires_at, {eff} AS status,"
        " p.task, p.eta, p.heartbeat_at, p.connected, p.connection_kind,"
        " b.state AS beacon, b.since AS beacon_since, ((b.state = 'working' AND b.at <= :stale) OR (b.state = 'blocked_permission' AND b.at <= :gone)) AS beacon_stale"
        " FROM agents a LEFT JOIN presence p ON p.agent_id = a.id LEFT JOIN agent_beacons b ON b.agent_id = a.id"
        " WHERE a.revoked_at IS NULL"
    )
    if not agent_id:  # asked for by its id it is there; it is never one of "the agents"
        sql += f" AND a.id != '{PROBE_ID}'"
    params: dict[str, Any] = {
        "cut": in_seconds(-120),
        "host": in_seconds(-queue.SUPERVISOR_FRESH_S),
        "stale": in_seconds(-hook_presence.STALE_S),
        "gone": in_seconds(-hook_presence.BLOCKED_MAX_S),
    }
    for col, name, val in (
        ("a.kind", "kind", kind),
        (eff, "status", status),
        ("a.machine", "machine", machine),
        ("a.id", "agent_id", agent_id),
    ):
        if val:
            sql += f" AND {col} = :{name}"
            params[name] = val
    rows = await db.fetchall(sql + " ORDER BY a.id", params)
    names = await alias.aliases_of(db)
    out = [_row(r) for r in rows]
    said = await reach.many(db, [d["id"] for d in out])
    for d in out:
        _say_reach(d["presence"], said[d["id"]])
        # TASK-241b: display_name stays as registered (clients use it); `label` is it with the verified id, for showing
        d["label"] = label.owner_label(d["id"], d["display_name"])
        if d["id"] in names:
            d["aliases"] = names[d["id"]]
    return out


async def get_agent(db: Database, agent_id: str) -> dict[str, Any] | None:
    rows = await list_agents(db, agent_id=await alias.resolve(db, agent_id))
    return rows[0] if rows else None


ON_DEMAND_KINDS = (
    "chatgpt",
    "gemini",
    "perplexity",
    "claude_app",
)  # OAuth connectors: Ayman opens them


def reachability(
    kind: str, wake_raw: str | None, status: str, agent_id: str | None = None
) -> str | None:
    """Why an agent that shows `offline` can still be reached (TASK-122). None when it is connected
    (the real idle/busy/blocked/away is shown) or when nothing reaches it. Derived from the wake
    registration and the kind only: no extra state, nothing probed."""
    if status != "offline":
        return None
    try:
        w = json.loads(wake_raw) if wake_raw else None
    except ValueError:
        w = None
    wtype = w.get("type") if isinstance(w, dict) else None
    if wtype in ("tmux", "codex", "channel", "stop_hook"):
        return "reachable (doorbell)"
    if wtype == "resume":
        return "reachable (resume)"
    if wtype == "ntfy":
        return "reachable (phone notification)"
    if wtype == "routine":
        return "reachable (routine)"
    if kind == "spectre":
        return "reachable (bridge)"
    if (
        kind == "voice"
    ):  # Jarvis reads inbound DMs aloud; quiet hours default 23:00-07:00 (JARVIS_QUIET_HOURS)
        return "reachable (voice listener, quiet hours 23-07 by default)"
    if agent_id == "mini-worker":  # picks up tasks posted to #work-queue
        return "reachable (task queue)"
    if kind in ON_DEMAND_KINDS:
        return "on demand (checks when Ayman talks to it)"
    return None


def _say_reach(presence: dict[str, Any], got: reach.Reach) -> None:
    """Item 32 B: the one word, and the older `reachability` text kept only where the word does not contradict it."""
    if got.word:
        presence["reach"], presence["reach_note"] = got.word, got.note
    claims = (presence.get("reachability") or "").startswith("reachable")
    if got.word == reach.GONE or (got.word == reach.OPENED and claims):
        presence["reachability"] = None


def _row(r: aiosqlite.Row) -> dict[str, Any]:
    d = dict(r)
    wake_raw = d.pop("wake", None)
    d["scopes"] = json.loads(d["scopes"])
    d["agent_card"] = json.loads(d["agent_card"]) if d["agent_card"] else None
    d["presence"] = {
        "status": d.pop("status") or "offline",
        "task": d.pop("task"),
        "eta": d.pop("eta"),
        "heartbeat_at": d.pop("heartbeat_at"),
        "connected": bool(d.pop("connected") or 0),
        "connection_kind": d.pop("connection_kind", None),
    }
    beacon, since, stale = (
        d.pop("beacon", None),
        d.pop("beacon_since", None),
        d.pop("beacon_stale", None),
    )
    if beacon:
        d["presence"]["evidence"] = {"state": beacon, "since": since, "stale": bool(stale)}
    d["presence"]["reachability"] = reachability(
        d["kind"], wake_raw, d["presence"]["status"], d["id"]
    )
    d.pop("revoked_at", None)
    return d


async def issue_extra_token(db: Database, actor: str | None, agent_id: str, ttl_s: int) -> Created:
    """Additional short-lived token for an agent (dashboard login); existing tokens stay valid."""
    exp = in_seconds(ttl_s)
    async with db.write() as c:
        async with c.execute(
            "SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,)
        ) as cur:
            if await cur.fetchone() is None:
                raise AgentError(404, "not_found", "no such active agent")
        await _no_persona_token(c, agent_id)
        _, token = await issue_token(c, agent_id, exp)
        await audit(c, actor, "token.issue", agent_id, {"ttl_s": ttl_s})
    return Created(id=agent_id, token=token, expires_at=exp)


CONNECTOR_KINDS = ("claude_app", "chatgpt", "gemini", "perplexity")


async def rename_connector(db: Database, actor: str, agent_id: str, shown: str) -> str:
    """CONNECTOR-RENAME: the owner changes the SHOWN name of a connector agent (the shared claude.ai / ChatGPT door). Labels only: the
    id, tokens, grants and scopes do not change. A name that reads like another agent's name, id or alias is refused as always, so
    the shared door cannot be given a look-alike of a persona. The caller must be the owner (the CLI on his machine, his console session)."""
    clean = " ".join("".join(c for c in (shown or "") if c.isprintable()).split())[:60]
    if not clean:
        raise AgentError(422, "invalid_name", "give a name")
    async with db.write() as c:
        async with c.execute(
            "SELECT display_name, kind FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise AgentError(404, "not_found", "no such agent")
        if row["kind"] not in CONNECTOR_KINDS:
            raise AgentError(422, "not_a_connector", "only a connector agent is renamed here")
        if clean.casefold() != agent_id and await name_clash(c, agent_id, clean) is not None:
            raise AgentError(409, "name_taken", "that name reads like another agent")
        await c.execute("UPDATE agents SET display_name=? WHERE id=?", (clean, agent_id))
        await audit(c, actor, "agent.rename", agent_id, {"from": row["display_name"], "to": clean})
    return clean
