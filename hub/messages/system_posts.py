"""The only two ways the hub itself tells anyone something (TASK-235). #ops is read by EVERY agent, cloud connectors included.

- `notify_owner` / `insert_owner`: for Ayman. A DM from `system` to him and nowhere else; the console's Needs-you reads it. Use
  this for anything with a name, title, reason, client, scope, repo or token age in it, and whenever in doubt.
- `insert_agent`: a DM from `system` to ONE agent about that agent's own queue (TASK-237: ids of what was held for it).
- `insert_shared`: for the few lines every agent may read. It takes a KEY, never text: the words are the fixed ones below.

A new system post that does neither fails tests/messages/test_system_posts.py."""

from __future__ import annotations

import contextlib
import json
import logging
from typing import Any

import aiosqlite

from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery.reaper import _ensure_dm
from hub.messages import attention

log = logging.getLogger("hub.system_posts")

OWNER = "ayman"
OWNER_ROOM = f"dm:{OWNER}:system"  # what reaper._ensure_dm("system", "ayman") makes; the daily digest is here too
OPS_ROOM = "room-ops"
KEEP_DAYS = 90

# every line the hub may put in a room all agents read: constants only, no names, no counts of anyone's things
SHARED_TEXT = {
    "public_exposure_failed": (
        "Public exposure check FAILED: something other than the public app may be published on the "
        "internet. Run `scripts/tailscale-expose.sh check` on the Mini and fix it."
    ),
    "public_exposure_recovered": "Public exposure check recovered: only the public app is published again.",
    "email_bridge_auth": (
        "Email bridge: Gmail credentials were rejected (invalid_grant). Re-run "
        "`python -m hub.bridges.gmail_auth`; see docs/runbooks/email-bridge.md."
    ),
    "slack_ring_expired": "Slack session expired: refresh the ring session",
}


async def _insert(
    c: aiosqlite.Connection, room: str, text: str, data: dict[str, Any], at: str | None
) -> int:
    cur = await c.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at, expires_at)"
        " VALUES (?, ?, 'system', 'system', ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', ?, ?))",
        (new_id(), room, text, json.dumps(data), at or now(), at or now(), f"+{KEEP_DAYS} days"),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


async def insert_shared(c: aiosqlite.Connection, alert: str, *, at: str | None = None) -> int:
    """A fixed line in #ops, inside the caller's transaction. An unknown key raises: there is no free text here."""
    seq = await _insert(c, OPS_ROOM, SHARED_TEXT[alert], {"alert": alert}, at)
    if attention.ON:  # TASK-244: of the fixed lines, only a broken public exposure interrupts
        cls = attention.INTERRUPT if alert == "public_exposure_failed" else attention.REPORT
        await attention.record(c, seq, cls, f"ops:{alert}", None, at or now())
    return seq


async def insert_owner(
    c: aiosqlite.Connection,
    text: str,
    data: dict[str, Any],
    *,
    at: str | None = None,
    cls: str = attention.REPORT,  # TASK-244: how much this may interrupt him, chosen by the CALLER'S CODE, never from data
    subject: str | None = None,
    deadline: str | None = None,
) -> int | None:
    """A line for Ayman only, inside the caller's transaction. None (and a log line) on a hub with no owner agent: it is
    never sent anywhere else instead."""
    async with c.execute("SELECT 1 FROM agents WHERE id=?", (OWNER,)) as cur:
        if await cur.fetchone() is None:
            log.warning("no owner agent: system notice %s not posted", data.get("alert"))
            return None
    await _ensure_dm(c, "system", OWNER)
    seq = await _insert(c, OWNER_ROOM, text, data, at)
    if attention.ON:
        await attention.record(
            c, seq, cls, subject or str(data.get("alert") or f"line:{seq}"), deadline, at or now()
        )
    return seq


async def insert_agent(
    c: aiosqlite.Connection,
    agent_id: str,
    text: str,
    data: dict[str, Any],
    *,
    at: str | None = None,
) -> tuple[str, int]:
    """A line for one agent only, inside the caller's transaction."""
    room = await _ensure_dm(c, "system", agent_id)
    return room, await _insert(c, room, text, data, at)


async def published(notifier: Any, room: str, seq: int | None) -> None:
    """After commit: tell the delivery layer. The row is already there, so a failure here is not one."""
    if notifier is None or seq is None:
        return
    with contextlib.suppress(Exception):
        await notifier.publish(room, seq, [OWNER] if room == OWNER_ROOM else [])


async def notify_owner(
    db: Database,
    notifier: Any,
    text: str,
    data: dict[str, Any],
    *,
    at: str | None = None,
    cls: str = attention.REPORT,
) -> int | None:
    async with db.write() as c:
        seq = await insert_owner(c, text, data, at=at, cls=cls)
    await published(notifier, OWNER_ROOM, seq)
    return seq
