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


async def issue_token(
    conn: aiosqlite.Connection, agent_id: str, expires_at: str | None
) -> tuple[str, str]:
    """Insert a token row inside the caller's write transaction. Returns (token_id, plaintext)."""
    token = generate_token()
    token_id = new_id()
    await conn.execute(
        "INSERT INTO tokens(id, agent_id, hash, created_at, expires_at) VALUES (?,?,?,?,?)",
        (token_id, agent_id, hash_token(token), now(), expires_at),
    )
    return token_id, token
