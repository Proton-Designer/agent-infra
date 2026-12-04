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


async def issue_token(
    conn: aiosqlite.Connection, agent_id: str, expires_at: str | None
) -> tuple[str, str]:
    """Insert a token row inside the caller's write transaction. Returns (token_id, plaintext). Refuses a persona, whatever path asks
    (rotate, a dashboard login token, OAuth, the CLI): the one place every token is made."""
    async with conn.execute("SELECT 1 FROM personas WHERE agent_id=?", (agent_id,)) as cur:
        if await cur.fetchone() is not None:
            raise PersonaToken(PERSONA_RULE)
    token = generate_token()
    token_id = new_id()
    await conn.execute(
        "INSERT INTO tokens(id, agent_id, hash, created_at, expires_at) VALUES (?,?,?,?,?)",
        (token_id, agent_id, hash_token(token), now(), expires_at),
    )
    return token_id, token
