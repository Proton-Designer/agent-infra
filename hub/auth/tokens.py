"""Token generation and hashing. Plaintext is returned once and never stored."""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import UTC, datetime, timedelta

import aiosqlite

from hub.db.util import new_id, now

PREFIX = "ahk_"


def generate_token() -> str:
    return PREFIX + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def in_seconds(seconds: int) -> str:
    """UTC ISO-8601 'Z' timestamp, same format as hub.db.util.now()."""
    dt = datetime.now(UTC) + timedelta(seconds=seconds)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class PersonaToken(ValueError):
    """A persona never holds a token of its own (PERSONA-TOKEN)."""


PERSONA_RULE = (
    "a persona is one of a connector's registered chats and speaks only through that connector's token: it can never hold a token of"
    " its own (rotate or issue the connector's token instead)"
)


def persona_barred_sql(agent: str, audience: str) -> str:
    """SQL for PERSONA-TOKEN: 1 when `agent` is a persona and `audience` (the resource a token is for) is not an address the owner gave
    that very persona (hub/oauth/slots.py). Such an address is the one way in a persona has besides its connector, so a move can be
    tried out while the old way still works. A token without an audience is always barred."""
    return (
        f"(SELECT 1 FROM personas p WHERE p.agent_id = {agent} AND NOT EXISTS (SELECT 1 FROM cloud_slots s"
        f" WHERE s.agent_id = p.agent_id AND ({audience} LIKE '%/a/' || s.slug || '/mcp'"
        f" OR {audience} LIKE '%/a/' || s.slug || '/brain/mcp')))"
    )


async def issue_token(
    conn: aiosqlite.Connection,
    agent_id: str,
    expires_at: str | None,
    audience: str | None = None,
) -> tuple[str, str]:
    """Insert a token row inside the caller's write transaction. Returns (token_id, plaintext). Refuses a persona, whatever path asks
    (rotate, a dashboard login token, OAuth, the CLI): the one place every token is made."""
    async with conn.execute(
        f"SELECT {persona_barred_sql(':agent', ':audience')} AS barred",
        {"agent": agent_id, "audience": audience},
    ) as cur:
        row = await cur.fetchone()
    if row is not None and row[0]:
        raise PersonaToken(PERSONA_RULE)
    token = generate_token()
    token_id = new_id()
    await conn.execute(
        "INSERT INTO tokens(id, agent_id, hash, created_at, expires_at, audience) VALUES (?,?,?,?,?,?)",
        (token_id, agent_id, hash_token(token), now(), expires_at, audience),
    )
    return token_id, token
