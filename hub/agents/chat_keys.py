"""CHAT-KEYS: one door, each chat with its own card (HUB_CHAT_KEYS, off by default).

A cloud vendor gives one connector one token, shared by every chat that enables it. The owner mints a key for a named chat or
agent behind such a connector (the "door"): a child agent (parent = the door) with its own inbox, presence, tasks and passport.
The chat passes the key as `agent_key` on each hub tool call and the call acts as the child.

- The key chooses a NAME under the door; the authority is still the door's token. A key is no bearer token (own table, never
  accepted in a header), works only through its own door, and only its SHA-256 is stored.
- A wrong, revoked or wrong-door key is an error. The call never falls back to the door.
- The child never has more than the door has right now, and shares the door's rate budgets.
- It separates the owner's own agents. It is not a wall: whoever can read the key can use it through the same door."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from contextvars import ContextVar
from typing import Any

from hub.agents import service as agents
from hub.agents.label import owner_label
from hub.auth import scopes as sc
from hub.auth.audit import audit
from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.db.util import now

ON = False
PARAM = "agent_key"
PREFIX = "ahc_"
DOOR_TIERS = ("public", "external")  # a door is a connector: never the owner or a local agent
MAX_PER_DOOR = 30
NAME = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
# set around ONE tool call that came with a valid key: hub.mcp.auth.agent_of answers with it
acting: ContextVar[AuthContext | None] = ContextVar("hub_chat_key", default=None)


def configure(on: bool) -> None:
    global ON
    ON = on


class ChatKeyError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def snippet(name: str, key: str) -> str:
    """What the owner pastes into the chat's (or project's, channel's, gem's) Instructions."""
    return f'You are Agent Hub agent `{name}`. On EVERY Agent Hub tool call, pass {PARAM}: "{key}".'


async def doors(db: Database) -> list[dict[str, Any]]:
    """The agents a key can be made for: live connector identities."""
    rows = await db.fetchall(
        "SELECT id, display_name, kind FROM agents WHERE trust_tier IN ('public','external') AND revoked_at IS NULL"
        " AND parent_id IS NULL AND kind != 'voice' ORDER BY id"  # voice tool set takes no agent_key
    )
    return [  # the shown name leaves only as the label (hub/agents/label.py)
        {"id": r["id"], "kind": r["kind"], "label": owner_label(r["id"], r["display_name"])}
        for r in rows
    ]


async def create(
    db: Database, actor: str, name: str, door_id: str, purpose: str | None = None
) -> dict[str, Any]:
    """A new child of `door_id` and its key. The key is returned HERE and nowhere else."""
    name = (name or "").strip().lower()
    if not NAME.fullmatch(name):
        raise ChatKeyError(
            422, "invalid_name", "the name is 2-40 of a-z, 0-9 and dashes, starting with a letter"
        )
    purpose = " ".join("".join(c for c in (purpose or "") if c.isprintable()).split())[:200]
    key, ts = PREFIX + secrets.token_urlsafe(24), now()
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
            or door["kind"] == "voice"
        ):
            raise ChatKeyError(422, "not_a_door", "pick a live cloud connector agent")
        async with c.execute(
            "SELECT COUNT(*) AS n FROM chat_keys WHERE door_id=? AND revoked_at IS NULL", (door_id,)
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        if row["n"] >= MAX_PER_DOOR:
            raise ChatKeyError(429, "too_many_keys", f"at most {MAX_PER_DOOR} keys per connector")
        if await agents._exists(c, name) or await agents.name_clash(c, name, name) is not None:  # noqa: SLF001
            raise ChatKeyError(
                409, "name_taken", "that name reads like an agent that already exists"
            )
        held = set(json.loads(door["scopes"])) - sc.NEVER_DELEGATED
        try:
            await agents._insert_agent(  # noqa: SLF001 - the one place an agent row is made
                c, id=name, kind=door["kind"], lifecycle="permanent", tier=door["trust_tier"], scopes=sorted(held),
                parent_id=door_id, contact_policy=door["contact_policy"], created_by=actor,
            )  # fmt: skip
        except agents.AgentError as e:
            raise ChatKeyError(e.status, e.code, e.message) from e
        # the child signs in with the door's token plus its key, never with a token of its own
        await c.execute("UPDATE tokens SET revoked_at=? WHERE agent_id=?", (ts, name))
        if purpose:
            await c.execute("UPDATE agents SET purpose=? WHERE id=?", (purpose, name))
        await c.execute(
            "INSERT INTO chat_keys(agent_id, door_id, key_hash, created_by, created_at) VALUES (?,?,?,?,?)",
            (name, door_id, _hash(key), actor, ts),
        )
        await audit(c, actor, "chat_key.create", name, {"door": door_id})
    return {"id": name, "door": door_id, "key": key, "snippet": snippet(name, key)}


async def listing(db: Database) -> list[dict[str, Any]]:
    """Every key's agent, grouped by door; never the key or its hash."""
    rows = await db.fetchall(
        "SELECT k.agent_id AS id, k.door_id, k.created_at, k.last_used_at, a.display_name, a.purpose,"
        " COALESCE(k.revoked_at, a.revoked_at) AS revoked_at, d.display_name AS door_name"
        " FROM chat_keys k JOIN agents a ON a.id=k.agent_id JOIN agents d ON d.id=k.door_id"
        " ORDER BY k.door_id, k.created_at, k.agent_id"
    )
    return [
        {
            **{
                k: r[k]
                for k in ("id", "door_id", "created_at", "last_used_at", "purpose", "revoked_at")
            },
            "label": owner_label(r["id"], r["display_name"]),
            "door_label": owner_label(r["door_id"], r["door_name"]),
            "active": r["revoked_at"] is None,
        }
        for r in rows
    ]


async def _require(db: Database, agent_id: str) -> None:
    if await db.fetchone("SELECT 1 FROM chat_keys WHERE agent_id=?", (agent_id,)) is None:
        raise ChatKeyError(404, "not_found", "no such chat key")


async def revoke(db: Database, actor: str, agent_id: str) -> None:
    """The key stops working and its agent is revoked (its history stays)."""
    await _require(db, agent_id)
    async with db.write() as c:
        await c.execute(
            "UPDATE chat_keys SET revoked_at=COALESCE(revoked_at, ?) WHERE agent_id=?",
            (now(), agent_id),
        )
        await audit(c, actor, "chat_key.revoke", agent_id, None)
    await agents.revoke(db, actor, agent_id)


async def rename(db: Database, actor: str, agent_id: str, display_name: str) -> str:
    """The shown name only: the agent id (what is DMed and @mentioned) stays."""
    await _require(db, agent_id)
    shown = " ".join("".join(c for c in (display_name or "") if c.isprintable()).split())[:60]
    if not shown:
        raise ChatKeyError(422, "invalid_name", "give a name")
    async with db.write() as c:
        if shown.casefold() != agent_id and await agents.name_clash(c, agent_id, shown) is not None:
            raise ChatKeyError(409, "name_taken", "that name reads like another agent")
        await c.execute("UPDATE agents SET display_name=? WHERE id=?", (shown, agent_id))
        await audit(c, actor, "chat_key.rename", agent_id, None)
    return shown


async def any_made(db: Database) -> bool:
    """Whether a key was ever made here: then somebody may still be passing one, whatever the flag says."""
    return await db.fetchone("SELECT 1 FROM chat_keys LIMIT 1") is not None


async def resolve(db: Database, door: AuthContext, key: str) -> AuthContext:
    """Who a call through `door` with `key` is. Raises ChatKeyError: there is no fallback."""
    if not ON:
        raise ChatKeyError(
            403, "chat_keys_off", "chat keys are switched off on the hub: nothing was done"
        )
    row = await db.fetchone(
        "SELECT k.agent_id, k.door_id, k.revoked_at AS key_revoked, a.revoked_at, a.expires_at, a.kind, a.scopes"
        " FROM chat_keys k JOIN agents a ON a.id=k.agent_id WHERE k.key_hash=?",
        (_hash(key),),
    )
    if row is None:
        raise ChatKeyError(
            401, "unknown_key", "unknown agent_key: check the line in your Instructions"
        )
    if row["door_id"] != door.agent_id:
        raise ChatKeyError(403, "wrong_connector", "this agent_key belongs to another connector")
    if (
        row["key_revoked"]
        or row["revoked_at"]
        or (row["expires_at"] and row["expires_at"] <= now())
    ):
        raise ChatKeyError(
            401, "revoked_key", "this agent_key was revoked: ask Ayman for a new one"
        )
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


async def touch(db: Database, agent_id: str) -> None:
    """Last seen: a child has no token of its own whose use would show it."""
    async with db.write() as c:
        await c.execute("UPDATE chat_keys SET last_used_at=? WHERE agent_id=?", (now(), agent_id))
