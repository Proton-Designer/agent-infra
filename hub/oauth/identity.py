"""TASK-222: a connector on the plain address (/mcp) is not a name.

claude.ai (like every cloud app) gives one connector one token, shared by every chat that enables it, so the hub cannot tell those
chats apart. Only an address of its own (/a/<slug>/mcp, one per chat you want named) carries a name. The invariant: an agent never
holds both a plain grant and a named-slot grant.

`split_shared` repairs a violation WITHOUT a new sign-in: the plain grant, its refresh chains and its live access tokens move to a
low-key agent of their own; the named agent keeps its id, name, rooms, history and slot tokens. It runs only with
HUB_OAUTH_SPLIT_SHARED=1 (it renames whoever is talking over the plain connector, so the owner chooses the moment)."""

from __future__ import annotations

import json
import logging
import re
import secrets
from typing import Any
from urllib.parse import urlsplit

from hub.agents import brain_defaults, personas
from hub.agents.label import owner_label
from hub.auth.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.messages.envelope import via_label
from hub.oauth import service, slots

log = logging.getLogger("hub.oauth")


async def labels(db: Database) -> dict[str, str]:
    """agent id -> which connector it speaks through ("claude.ai /a/duet", "claude.ai shared connector")."""
    out: dict[str, str] = {}
    for r in await db.fetchall(
        "SELECT agent_id, MIN(client_id) AS client, group_concat(slot, ',') AS slots FROM oauth_grants GROUP BY agent_id"
    ):
        out[r["agent_id"]] = via_label(r["client"], r["slots"])
    return out | await personas.labels(db)  # CHAT-PERSONAS: "persona of <door>"


async def multiply_bound(db: Database) -> list[dict[str, Any]]:
    """Agents more than one grant speaks as (the console warns about each)."""
    rows = await db.fetchall(
        "SELECT g.agent_id, a.display_name, COUNT(*) AS n, SUM(g.slot = '') AS plain, SUM(g.slot <> '') AS named,"
        " group_concat(CASE WHEN g.slot = '' THEN '/mcp' ELSE '/a/' || g.slot END, ', ') AS addresses"
        " FROM oauth_grants g JOIN agents a ON a.id = g.agent_id WHERE a.revoked_at IS NULL GROUP BY g.agent_id HAVING COUNT(*) > 1"
    )
    return [
        {
            **dict(r),
            "label": owner_label(r["agent_id"], r["display_name"]),
            "mixed": bool(r["plain"] and r["named"]),
        }
        for r in rows
    ]


async def _target(db: Database, grant: Any) -> tuple[str, str, bool]:
    """(agent id, display name, must be created) for the plain connector of this client."""
    if grant["client_id"] == service.CLAUDE_CLIENT_ID:
        row = await db.fetchone(
            "SELECT revoked_at, (SELECT COUNT(*) FROM oauth_grants g WHERE g.agent_id = a.id AND g.slot <> '') AS named"
            " FROM agents a WHERE a.id = ?",
            (slots.CHAT_AGENT_ID,),
        )
        if row is None:
            return slots.CHAT_AGENT_ID, "Claude chat", True
        if row["revoked_at"] is None and not row["named"]:
            return slots.CHAT_AGENT_ID, "Claude chat", False
    host = urlsplit(grant["client_id"]).hostname or "client"
    stem = re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")[:30]
    name = f"{grant['client_name']} chat"[:60]
    return f"oauth-{stem}-{secrets.token_hex(3)}", name, True


async def _held(c: Any, agent_id: str) -> tuple[list[str], str]:
    """(scopes, contact policy) of an agent, read on the open write transaction."""
    async with c.execute(
        "SELECT scopes, contact_policy FROM agents WHERE id = ?", (agent_id,)
    ) as cur:
        r = await cur.fetchone()
    return json.loads(r["scopes"]), r["contact_policy"]


async def enforce(db: Database, enabled: bool) -> None:
    """The invariant at sign-in and refresh time (HUB_OAUTH_SPLIT_SHARED). A failure is logged and never fails the sign-in: the
    Connections warning stays until it succeeds."""
    if not enabled:
        return
    try:
        await split_shared(db)
    except Exception:
        log.exception("splitting shared connector identities failed: see the Connections warning")


async def split_shared(db: Database) -> list[dict[str, str]]:
    """Move every plain grant that shares an agent with a named slot to its own agent. Idempotent. Returns what moved."""
    moved: list[dict[str, str]] = []
    shared = await db.fetchall(
        "SELECT g.client_id, g.client_name, g.agent_id, a.kind FROM oauth_grants g JOIN agents a ON a.id = g.agent_id"
        " WHERE g.slot = '' AND a.revoked_at IS NULL AND EXISTS"
        " (SELECT 1 FROM oauth_grants n WHERE n.agent_id = g.agent_id AND n.slot <> '') ORDER BY g.client_id"
    )
    plain_clients: dict[str, int] = {}
    for g in shared:
        plain_clients[g["agent_id"]] = plain_clients.get(g["agent_id"], 0) + 1
    for g in shared:
        old, ts = g["agent_id"], now()
        async with db.write() as c:
            if not await db.fetchone(
                "SELECT 1 FROM oauth_grants WHERE client_id = ? AND slot = '' AND agent_id = ?",
                (g["client_id"], old),
            ):
                continue  # moved by another sign-in or refresh at the same moment: a second move would tear grant and tokens apart
            new, name, create = await _target(db, g)
            if create:
                await service._new_agent(c, db, None, new, g["kind"], [], name)
            # the split never widens: the new identity gets at most what the old one holds NOW (the owner may have narrowed it)
            held, policy = await _held(c, old)
            if create:
                wanted = brain_defaults.approve_scopes(list(service.AUTO_SCOPES), new, auto=True)
            else:
                wanted, _ = await _held(c, new)
            await c.execute(
                "UPDATE agents SET scopes = ? WHERE id = ?",
                (json.dumps([s for s in wanted if s in held]), new),
            )
            if policy != "open":
                await c.execute("UPDATE agents SET contact_policy = ? WHERE id = ?", (policy, new))
            await c.execute(
                "UPDATE oauth_grants SET agent_id = ? WHERE client_id = ? AND slot = ?",
                (new, g["client_id"], ""),
            )
            await c.execute(
                "UPDATE oauth_refresh SET agent_id = ? WHERE agent_id = ? AND client_id = ? AND resource NOT LIKE '%/a/%'",
                (new, old, g["client_id"]),
            )
            await c.execute(
                "UPDATE oauth_requests SET agent_id = ? WHERE agent_id = ? AND client_id = ? AND resource NOT LIKE '%/a/%'"
                " AND status IN ('approved','issued')",
                (new, old, g["client_id"]),
            )
            # access tokens do not name their client: with one plain client they are its own and move with it; with several they
            # cannot be told apart, so they end and each client's next refresh issues one for the right agent
            sole = plain_clients[old] == 1
            await c.execute(
                f"UPDATE tokens SET {'agent_id' if sole else 'revoked_at'} = ? WHERE agent_id = ? AND audience IS NOT NULL"
                " AND audience NOT LIKE '%/a/%' AND revoked_at IS NULL",
                (new if sole else ts, old),
            )
            await audit(
                c, None, "oauth.split_shared", old, {"to": new, "client_id": g["client_id"]}
            )
        moved.append({"from": old, "to": new, "client_id": g["client_id"]})
        log.warning("plain connector given its own identity", extra={"from": old, "to": new})
    return moved
