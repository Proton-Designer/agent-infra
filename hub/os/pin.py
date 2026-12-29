"""The owner PIN: 4-8 digits, scrypt-hashed in `os_pin`, with a lockout on `os_attempts`.

A PIN is a weak secret by nature (10^4 .. 10^8 values; 4 digits by the owner's choice, 2026-11-23), so the protection is the lockout: 10 failures in 10 minutes from
one source, or 40 from all sources together, refuse every further try (right or wrong) until the window passes. Security is
deliberately modest tonight by the owner's own request (docs: OPEN_QUESTIONS); the admin API never accepts this PIN."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta

from hub.db.conn import Database
from hub.db.util import new_id, now

PIN_RE = re.compile(r"^\d{4,8}$")
WINDOW_S = 600
MAX_FAILS_PER_IP = 10
MAX_FAILS_ALL = 40
SESSION_TTL_S = 30 * 24 * 3600
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


class PinError(Exception):
    pass


def _hash(pin: str, salt: bytes) -> str:
    return hashlib.scrypt(pin.encode(), salt=salt, **_SCRYPT).hex()


async def set_pin(db: Database, pin: str) -> None:
    if not PIN_RE.fullmatch(pin):
        raise PinError("the PIN must be 4 to 8 digits")
    salt = secrets.token_bytes(16)
    async with db.write() as c:
        await c.execute(
            "INSERT INTO os_pin(id, salt, hash, updated_at) VALUES (1, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET salt=excluded.salt, hash=excluded.hash, updated_at=excluded.updated_at",
            (salt.hex(), _hash(pin, salt), now()),
        )


async def clear_pin(db: Database) -> None:
    async with db.write() as c:
        await c.execute("DELETE FROM os_pin")


async def has_pin(db: Database) -> bool:
    return await db.fetchone("SELECT 1 FROM os_pin WHERE id=1") is not None


def _since(window_s: int = WINDOW_S) -> str:
    return (datetime.now(UTC) - timedelta(seconds=window_s)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def locked_for(db: Database, ip: str) -> int:
    """Seconds until a try is allowed again for this source (0 = allowed)."""
    since = _since()
    mine = await db.fetchall(
        "SELECT at FROM os_attempts WHERE ok=0 AND ip=? AND at > ? ORDER BY at", (ip, since)
    )
    everyone = await db.fetchall(
        "SELECT at FROM os_attempts WHERE ok=0 AND at > ? ORDER BY at", (since,)
    )
    wait = 0
    for rows, cap in ((mine, MAX_FAILS_PER_IP), (everyone, MAX_FAILS_ALL)):
        if len(rows) >= cap:
            oldest = datetime.fromisoformat(rows[len(rows) - cap]["at"].replace("Z", "+00:00"))
            left = (
                int((oldest + timedelta(seconds=WINDOW_S) - datetime.now(UTC)).total_seconds()) + 1
            )
            wait = max(wait, left)
    return max(0, wait)


async def check(db: Database, ip: str, pin: str) -> str:
    """'ok' | 'bad' | 'locked' | 'unset'. Every try is recorded; a locked source is not even compared. The try is counted as a failed
    one BEFORE the PIN is compared (that takes a moment, on purpose), in the turn that asks whether one is allowed: many guesses at
    the same moment cannot all get in under the lock."""
    if await locked_for(db, ip):
        return "locked"
    row = await db.fetchone("SELECT salt, hash FROM os_pin WHERE id=1")
    if row is None:
        return "unset"
    async with db.write() as c:
        if await locked_for(db, ip):
            return "locked"
        attempt = new_id()
        await c.execute(
            "INSERT INTO os_attempts(id, at, ip, ok) VALUES (?,?,?,0)", (attempt, now(), ip)
        )
        await c.execute("DELETE FROM os_attempts WHERE at < ?", (_since(86400),))
    good = bool(PIN_RE.fullmatch(pin)) and hmac.compare_digest(
        _hash(pin, bytes.fromhex(row["salt"])), row["hash"]
    )
    if good:
        async with db.write() as c:
            await c.execute("UPDATE os_attempts SET ok=1 WHERE id=?", (attempt,))
    return "ok" if good else "bad"
