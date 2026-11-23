"""Server-bound second step for destructive console actions (TASK-065).

A plain `confirm=yes` field proves nothing: any client can post it. The confirm panel therefore carries a short-lived,
single-use token (`ct`) that the server minted when it rendered THAT panel: HMAC-SHA256 over action | subject | actor |
expiry with a per-process random key. A `confirm=yes` without a valid token for the same action, subject and owner
(missing, forged, expired, replayed, minted for something else) is treated as step one again: the panel is re-rendered
and nothing changes. The key lives in memory only, so a hub restart invalidates every open panel (safe: the owner
just clicks again). Actions: `revoke`, `rotate`, `toggle-<name>-off`, `goal-<id>-<status>`."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from collections.abc import Callable

from fastapi import Request

from hub.auth.audit import audit
from hub.auth.limiter import client_ip
from hub.db.conn import Database

TTL_S = 120
_KEY = os.urandom(32)  # per process
_used: dict[str, int] = {}  # token -> expiry: single use, pruned as they expire


def _mac(action: str, subject: str, actor: str, exp: int, nonce: str) -> str:
    msg = f"{action}\x1f{subject}\x1f{actor}\x1f{exp}\x1f{nonce}".encode()
    return hmac.new(_KEY, msg, hashlib.sha256).hexdigest()[:32]


def mint(action: str, subject: str, actor: str, *, clock: Callable[[], float] = time.time) -> str:
    exp = int(clock()) + TTL_S
    nonce = secrets.token_hex(
        6
    )  # two panels in the same second get different tokens (single use must not collide)
    return f"{exp}.{nonce}.{_mac(action, subject, actor, exp, nonce)}"


HEX = frozenset("0123456789abcdef")


def verdict(
    token: str,
    action: str,
    subject: str,
    actor: str,
    *,
    clock: Callable[[], float] = time.time,
) -> str:
    """ "ok" (consumes the token: once per valid token), "used" (a genuine token for this action/subject/owner that was
    already spent: a double submit) or "invalid" (missing, malformed, forged, expired, minted for something else).
    Never raises: the token is attacker-controlled text (non-ASCII, unicode digits, any length)."""
    now = int(clock())
    for t in [t for t, e in _used.items() if e < now]:
        del _used[t]
    parts = (token or "").split(".")
    if len(parts) != 3:
        return "invalid"
    exp_s, nonce, mac = parts
    # ASCII only: str.isdigit() is True for "²" (int() then raises) and compare_digest refuses non-ASCII str
    if not (exp_s.isascii() and exp_s.isdigit() and 1 <= len(exp_s) <= 12):
        return "invalid"
    if not (len(mac) == 32 and len(nonce) == 12 and set(mac) <= HEX and set(nonce) <= HEX):
        return "invalid"
    exp = int(exp_s)
    if exp < now or exp > now + TTL_S:  # expired, or minted with a longer life than we ever give
        return "invalid"
    if not hmac.compare_digest(mac.encode(), _mac(action, subject, actor, exp, nonce).encode()):
        return "invalid"
    if token in _used:
        return "used"
    _used[token] = exp
    return "ok"


def check(
    token: str,
    action: str,
    subject: str,
    actor: str,
    *,
    clock: Callable[[], float] = time.time,
) -> bool:
    """True once per valid token: right action, subject and owner, not expired, not used before."""
    return verdict(token, action, subject, actor, clock=clock) == "ok"


async def denied(
    db: Database, request: Request, actor: str, action: str, subject: str, reason: str
) -> None:
    """Audit a `confirm=yes` that was refused (reason: invalid | used). Never the token itself."""
    async with db.write() as c:
        await audit(
            c, actor, "console.confirm_denied", subject,
            {"action": action, "reason": reason, "ip": client_ip(request)},
        )  # fmt: skip
