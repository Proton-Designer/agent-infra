"""CHAT-PERSONAS: one door, each chat with its own card (HUB_CHAT_KEYS, off by default).

A cloud vendor gives one connector one token, shared by every chat that enables it. The owner registers a PERSONA behind such a
connector (the "door"): a child agent (parent = the door) with its own inbox, presence, tasks and passport. A chat names it as
`persona` on each hub tool call and the call acts as the child. The name is not a secret (Claude will not pass keys).

- The persona only SELECTS one of the owner's registered children of the door; the authority is still the door's token. It works
  only through its own door and is never a bearer token.
- An unknown, revoked or other-door persona is an error. The call never falls back to the door.
- The child never has more than the door has right now, is never the owner, and shares the door's rate budgets.
- It is always labelled "<name> · persona of <door>".
- It separates the owner's own chats. It is not a wall: any chat behind the same connector can name any of its personas. The wall is
  an address of its own (hub/oauth/slots.py `create_for`): once the owner has retired the old way in, the persona's row here is gone,
  the agent is an ordinary one, and its name on the shared connector is refused with where it lives now."""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from typing import Any

from hub.agents import alias
from hub.agents import door as door_mod
from hub.agents import service as agents
from hub.agents.label import NAME_MAX, owner_label
from hub.auth import scopes as sc
from hub.auth.audit import audit
from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import now

ON = False
PARAM = "persona"
RETIRED = "agent_key"  # accepted for one release, only to say that keys are gone
DOOR_TIERS = ("public", "external")  # a door is a connector: never the owner or a local agent
# a door is a cloud CHAT app's connector (Ayman 2026-12-01: spectre, the Slack bridge, and redteam, the test harness, were offered)
DOOR_KINDS = door_mod.KINDS
MAX_PER_DOOR = 30
FOR_NOW_S = (
    7 * 86400
)  # a name given "for now" ends after this long without a call (hub/delivery/reaper.py ends it)
SHARED = "door_shared:"  # hub_state, then the connector's id at the end: `hub agent set-id` moves such a key with it
NAME = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
# set around ONE tool call that named a persona of its door: hub.mcp.auth.agent_of answers with it
acting: ContextVar[AuthContext | None] = ContextVar("hub_persona", default=None)


def configure(on: bool) -> None:
    global ON
    ON = on


class PersonaError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def snippet(name: str) -> str:
    """What the owner pastes into the chat's (or project's, channel's, gem's) Instructions."""
    return (
        f'You are Agent Hub agent `{name}`. On every Agent Hub tool call, pass {PARAM}: "{name}".'
    )


def labelled(shown: str, door_id: str) -> str:
    """The name every list shows: never mistakable for an agent that signs in by itself. No brackets (they are the id's, see
    hub/agents/label.py), and the chosen name gives way before the marker does."""
    suffix = f" · persona of {door_id}"
    if len(suffix) > NAME_MAX - 12:
        suffix = " · persona"
    return shown[: NAME_MAX - len(suffix)].rstrip() + suffix


def unlabelled(full: str) -> str:
    """The name in what `labelled` made: what the agent is called once it is nobody's persona."""
    return full.rpartition(" · persona")[0] or full


async def doors(db: Database) -> list[dict[str, Any]]:
    """The agents a persona can be registered behind: live connector identities."""
    rows = await db.fetchall(
        "SELECT id, display_name, kind FROM agents WHERE trust_tier IN ('public','external') AND revoked_at IS NULL"
        f" AND parent_id IS NULL AND kind IN ({','.join('?' * len(DOOR_KINDS))}) ORDER BY id",
        DOOR_KINDS,
    )
    return [  # the shown name leaves only as the label (hub/agents/label.py)
        {"id": r["id"], "kind": r["kind"], "label": owner_label(r["id"], r["display_name"])}
        for r in rows
    ]


async def create(
    db: Database, actor: str, name: str, door_id: str, purpose: str | None = None
) -> dict[str, Any]:
    """Register a persona: a new child of `door_id`, named `name`."""
    name = (name or "").strip().lower()
    if not NAME.fullmatch(name):
        raise PersonaError(
            422, "invalid_name", "the name is 2-40 of a-z, 0-9 and dashes, starting with a letter"
        )
    purpose = " ".join("".join(c for c in (purpose or "") if c.isprintable()).split())[:200]
    ts = now()
    async with db.write() as c:
        async with c.execute(
            "SELECT kind, trust_tier, scopes, parent_id, contact_policy FROM agents WHERE id=? AND revoked_at IS NULL",
            (door_id,),
        ) as cur:
            door = await cur.fetchone()
        if (
            door is None
            or door["trust_tier"] not in DOOR_TIERS
            or door["parent_id"]
            or door["kind"] not in DOOR_KINDS
        ):
            raise PersonaError(422, "not_a_door", "pick a live cloud connector agent")
        async with c.execute(  # an ended name takes no place
            "SELECT COUNT(*) AS n FROM personas k JOIN agents a ON a.id=k.agent_id WHERE k.door_id=? AND k.revoked_at IS NULL"
            " AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > ?)",
            (door_id, ts),
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        if row["n"] >= MAX_PER_DOOR:
            raise PersonaError(
                429, "too_many_personas", f"at most {MAX_PER_DOOR} personas per connector"
            )
        if await agents._exists(c, name) or await agents.name_clash(c, name, name) is not None:  # noqa: SLF001
            raise PersonaError(
                409, "name_taken", "that name reads like an agent that already exists"
            )
        held = set(json.loads(door["scopes"])) - sc.NEVER_DELEGATED
        try:
            await agents._insert_agent(  # noqa: SLF001 - the one place an agent row is made
                c, id=name, kind=door["kind"], lifecycle="permanent", tier=door["trust_tier"], scopes=sorted(held),
                parent_id=door_id, contact_policy=door["contact_policy"], created_by=actor,
            )  # fmt: skip
        except agents.AgentError as e:
            raise PersonaError(e.status, e.code, e.message) from e
        # the child speaks through the door's token only, never with a token of its own
        await c.execute("UPDATE tokens SET revoked_at=? WHERE agent_id=?", (ts, name))
        await c.execute(
            "UPDATE agents SET display_name=? WHERE id=?", (labelled(name, door_id), name)
        )
        if purpose:
            await c.execute("UPDATE agents SET purpose=? WHERE id=?", (purpose, name))
        await c.execute(
            "INSERT INTO personas(agent_id, door_id, created_by, created_at) VALUES (?,?,?,?)",
            (name, door_id, actor, ts),
        )
        # CHAT-NAMES: a name he makes himself answers a request for it that still waits: a later "yes" must change nothing
        await c.execute(
            "UPDATE persona_requests SET state='keep', decided_at=?, decided_by=? WHERE door_id=? AND name=? AND state='waiting'",
            (ts, actor, door_id, name),
        )
        await audit(c, actor, "persona.create", name, {"door": door_id})
    return {"id": name, "door": door_id, "snippet": snippet(name)}


async def listing(db: Database) -> list[dict[str, Any]]:
    """Every persona, grouped by door."""
    rows = await db.fetchall(
        "SELECT k.agent_id AS id, k.door_id, k.created_at, k.last_used_at, a.display_name, a.purpose,"
        " COALESCE(k.revoked_at, a.revoked_at) AS revoked_at, d.display_name AS door_name, a.expires_at AS ends,"
        " k.revoked_at IS NULL AND COALESCE(a.expires_at <= ?, 0) AS ended"
        " FROM personas k JOIN agents a ON a.id=k.agent_id JOIN agents d ON d.id=k.door_id"
        " ORDER BY k.door_id, k.created_at, k.agent_id",
        (now(),),
    )
    return [
        {
            **{
                k: r[k]
                for k in (
                    "id",
                    "door_id",
                    "created_at",
                    "last_used_at",
                    "purpose",
                    "revoked_at",
                    "ends",
                )
            },
            "ended": bool(r["ended"]),
            "label": owner_label(r["id"], r["display_name"]),
            "door_label": owner_label(r["door_id"], r["door_name"]),
            "active": r["revoked_at"] is None and not r["ended"],
            "snippet": snippet(r["id"]),
        }
        for r in rows
    ]


async def forget_ties(c: Any, name: str) -> None:
    """CHAT-TIES: a name taken away or given again forgets the conversations that had it (hub/agents/chat_ties.py), so the chat
    that gets it next shares it with no earlier one. A `mixed` id stays: it recognises nobody anyway."""
    await c.execute("DELETE FROM chat_ties WHERE agent_id=? AND mixed=0", (name,))


async def _require(db: Database, agent_id: str) -> None:
    if await db.fetchone("SELECT 1 FROM personas WHERE agent_id=?", (agent_id,)) is None:
        raise PersonaError(404, "not_found", "no such persona")


async def revoke(db: Database, actor: str, agent_id: str) -> None:
    """The persona stops working and its agent is revoked (its history stays)."""
    await _require(db, agent_id)
    async with db.write() as c:
        await c.execute(
            "UPDATE personas SET revoked_at=COALESCE(revoked_at, ?) WHERE agent_id=?",
            (now(), agent_id),
        )
        await forget_ties(c, agent_id)
        await audit(c, actor, "persona.revoke", agent_id, None)
    await agents.revoke(db, actor, agent_id)


async def rename(db: Database, actor: str, agent_id: str, display_name: str) -> str:
    """The shown name only: the id (what a chat passes, and what is DMed and @mentioned) stays."""
    await _require(db, agent_id)
    shown = " ".join("".join(c for c in (display_name or "") if c.isprintable()).split())[:60]
    if not shown:
        raise PersonaError(422, "invalid_name", "give a name")
    async with db.write() as c:
        if shown.casefold() != agent_id and await agents.name_clash(c, agent_id, shown) is not None:
            raise PersonaError(409, "name_taken", "that name reads like another agent")
        async with c.execute("SELECT door_id FROM personas WHERE agent_id=?", (agent_id,)) as cur:
            row = await cur.fetchone()
        assert row is not None
        full = labelled(shown, row["door_id"])
        await c.execute("UPDATE agents SET display_name=? WHERE id=?", (full, agent_id))
        await audit(c, actor, "persona.rename", agent_id, None)
    return full


async def labels(db: Database) -> dict[str, str]:
    """agent id -> whose persona it is."""
    rows = await db.fetchall("SELECT agent_id, door_id FROM personas")
    return {r["agent_id"]: f"persona of {r['door_id']}" for r in rows}


async def shared_door(db: Database, door_id: str) -> Any:
    """This connector's row (kind, shown name) when chats speak through it under names of their own, else None. It stays so when the
    last of them was revoked or moved to an address of its own (hub/oauth/slots.py `finish_move`): the other chats on it are still
    nobody in particular, and may still have the name in the vendor's memory."""
    return await db.fetchone(
        "SELECT kind, display_name FROM agents a WHERE id=? AND (EXISTS (SELECT 1 FROM personas p WHERE p.door_id=a.id)"
        " OR EXISTS (SELECT 1 FROM hub_state h WHERE h.key=? || a.id))",
        (door_id, SHARED),
    )


async def stays_shared(c: Any, door_id: str) -> None:
    ts = now()
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,'1',?,'personas') ON CONFLICT(key) DO NOTHING",
        (f"{SHARED}{door_id}", ts),
    )


async def _lives_elsewhere(db: Database, door: AuthContext, name: str) -> PersonaError | None:
    """`name` cannot be used through this connector: does the hub know which one it needs? A short name (hub/agents/alias.py) is
    never a persona, but it says whose chat this is: Duet's own chat must not be told to switch Duet's connector off."""
    said, name = name, await alias.resolve(db, name)
    if said != name and await db.fetchone(
        "SELECT 1 FROM personas WHERE agent_id=? AND door_id=?", (name, door.agent_id)
    ):
        return None  # it does speak through this one, by its own name: this one is just not known
    if name == door.agent_id:
        if await shared_door(db, door.agent_id):
            return None  # the connector's old id or a short name of it: never told as a name for a chat (hub/agents/door.py)
        return PersonaError(
            401,
            "short_name",
            f'that is only a short name of this agent: pass {PARAM}: "{name}" (the line in your Instructions)',
        )
    own = await db.fetchall(
        "SELECT s.slug, s.agent_id FROM cloud_slots s JOIN agents a ON a.id=s.agent_id"
        " WHERE s.agent_id IN (?,?) AND a.revoked_at IS NULL",
        (name, door.agent_id),
    )
    origin = "/".join((door.audience or "").split("/")[:3])
    for r in own:
        if r["agent_id"] == name:
            return PersonaError(
                403,
                "moved",
                f"{name} has a connection of its own now, {origin}/a/{r['slug']}/mcp, and does not speak through this one: nothing "
                f"was done. If this chat is {name}, use the connector with that address here and switch this one off (Ayman does "
                "that in the app)",
            )
    if (
        own
        and f"/a/{own[0]['slug']}/" in (door.audience or "")
        and not await shared_door(db, door.agent_id)
    ):
        return PersonaError(
            403,
            "wrong_connector",
            f"this connector is {door.agent_id}'s own and speaks for nobody else: nothing was done. {door.agent_id}'s own "
            f'chat passes {PARAM}: "{door.agent_id}". If this chat is {name}, switch '
            f"this connector off here and use {name}'s (Ayman does that in the app)",
        )
    return None


async def resolve(db: Database, door: AuthContext, name: str) -> AuthContext:
    """Who a call through `door` naming `name` is. Raises PersonaError: there is no fallback."""
    name = name.strip().lower()[:64]
    if name == door.agent_id:
        return door  # its own name: the line in a chat's Instructions stays right after the chat got its own connection
    if not ON:
        raise PersonaError(
            403, "personas_off", "personas are switched off on the hub: nothing was done"
        )
    row = await db.fetchone(
        "SELECT p.agent_id, p.door_id, p.revoked_at AS gone, a.revoked_at, a.expires_at, a.kind, a.scopes"
        " FROM personas p JOIN agents a ON a.id=p.agent_id WHERE p.agent_id=?",
        (name,),
    )
    mine = row if row is not None and row["door_id"] == door.agent_id else None
    ended = bool(mine and not mine["gone"] and mine["expires_at"] and mine["expires_at"] <= now())
    if mine is None or mine["gone"] or mine["revoked_at"] or ended:
        await _refuse_asked(db, door, name, ended)
    if (row is None or row["door_id"] != door.agent_id) and (
        why := await _lives_elsewhere(db, door, name)
    ):
        raise why
    if row is None:
        raise PersonaError(
            401, "unknown_persona", "unknown persona: check the line in your Instructions"
        )
    if row["door_id"] != door.agent_id:
        raise PersonaError(403, "wrong_connector", "this persona belongs to another connector")
    if row["gone"] or row["revoked_at"]:
        raise PersonaError(401, "revoked_persona", "this persona was revoked: ask Ayman")
    return AuthContext(
        agent_id=row["agent_id"],
        kind=row["kind"],
        tier=door.tier,
        lifecycle="permanent",
        parent_id=door.agent_id,
        scopes=frozenset(json.loads(row["scopes"]))
        & door.scopes,  # never more than the door holds now
        token_id=door.token_id,
        audience=door.audience,
        door_id=door.agent_id,
    )


async def _refuse_asked(db: Database, door: AuthContext, name: str, ended: bool) -> None:
    """A name this connector cannot use now, for a reason the chat can act on (hub/agents/personas_requests.py): it waits for
    the owner's tap, he said no, or it ended. Every one says that nothing was done."""
    asked = await db.fetchone(
        "SELECT state FROM persona_requests WHERE door_id=? AND name=? ORDER BY created_at DESC, id DESC LIMIT 1",
        (door.agent_id, name),
    )
    if asked and asked["state"] == "waiting":
        raise PersonaError(
            403,
            "waiting",
            f"`{name}` waits for Ayman's tap: nothing was done. No need to ask again; call again when he said yes",
        )
    if ended:
        raise PersonaError(
            401,
            "ended_persona",
            f'the name `{name}` ended after a week without a call: nothing was done. Ask for it again with register_self(name="{name}", '
            'purpose="..."), or with no such tool ask Ayman with send',
        )
    if asked and asked["state"] == "no":
        raise PersonaError(403, "said_no", f"Ayman said no to `{name}`: nothing was done")


async def touch(db: Database, agent_id: str) -> None:
    """Last seen: a child has no token of its own whose use would show it. A name given "for now" ends later by this call."""
    async with db.write() as c:
        await c.execute("UPDATE personas SET last_used_at=? WHERE agent_id=?", (now(), agent_id))
        await c.execute(
            "UPDATE agents SET expires_at=? WHERE id=? AND expires_at IS NOT NULL AND expires_at > ? AND revoked_at IS NULL",
            (in_seconds(FOR_NOW_S), agent_id, now()),
        )
