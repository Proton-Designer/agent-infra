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


def check(
    token: str,
    action: str,
    subject: str,
    actor: str,
    *,
    clock: Callable[[], float] = time.time,
) -> bool:
    """True once per valid token: right action, subject and owner, not expired, not used before."""
    now = int(clock())
    for t in [t for t, e in _used.items() if e < now]:
        del _used[t]
    parts = (token or "").split(".")
    if len(parts) != 3:
        return False
    exp_s, nonce, mac = parts
    if not exp_s.isdigit() or len(mac) != 32 or len(nonce) != 12:
        return False
    exp = int(exp_s)
    if exp < now or exp > now + TTL_S:  # expired, or minted with a longer life than we ever give
        return False
    if not hmac.compare_digest(mac, _mac(action, subject, actor, exp, nonce)):
        return False
    if token in _used:
        return False
    _used[token] = exp
    return True
