"""The only two ways the hub itself tells anyone something (TASK-235). #ops is read by EVERY agent, cloud connectors included.

- `dispatch_owner` / `notify_owner`: for Ayman, each with the attention class of the code that raises it (TASK-244). A DM from `system` to him and nowhere else; the console's Needs-you reads it. Use
  this for anything with a name, title, reason, client, scope, repo or token age in it, and whenever in doubt.
- `insert_agent`: a DM from `system` to ONE agent about that agent's own queue (TASK-237: ids of what was held for it).
- `insert_shared`: for the few lines every agent may read. It takes a KEY, never text: the words are the fixed ones below.

A new system post that does neither fails tests/messages/test_system_posts.py."""

from __future__ import annotations

import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import aiosqlite

from hub.console import timefmt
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
    "connector_disconnected": "A cloud connector was disconnected from the hub: it has no sign-in left. Ayman has been told; see the Agents page.",
    "reach_all_ok": "Daily reachability check: every agent asked has read it.",
    "reach_failures": "Daily reachability check: some agents did not read it. See the Agents page.",
    "slack_ring_expired": "Slack session expired: refresh the ring session",
    "slack_peer_changed": "Spectre's Slack bot identity changed (same app, accepted): the ids are in Ayman's notice and the audit log (bridge.slack.peer_changed).",
    "slack_reply_dropped": "A reply from a Slack app in a bridged Spectre thread was dropped: see the audit log (bridge.slack.drop_alert).",
    "machine_silent": "A machine that should always be on has sent no health report for over five minutes. Ayman has been told; see the Machines page.",
    "service_down": "A core service on a machine has been down for over five minutes. Ayman has been told; see the Machines page.",
    "service_recovered": "A core service that had been down is running again.",
    "machine_recovered": "A machine that had gone quiet is reporting again.",
    "loop_returned": (
        "A part of the hub stopped by itself and does nothing until the hub starts again. "
        "/readyz names it under not_running; hub.log says when."
    ),
    "hub_away": "The hub was away for a while (off, asleep or held up): nothing was watched or sent in that time.",
    # PLAN-METER: said once per change of state
    "plan_normal": "Plan usage is back to NORMAL.",
    "plan_conserve": "Plan usage: CONSERVE (at or ahead of the weekly pace, or the 5-hour window is nearly full). Check plan_usage before big work.",
    "plan_exhausted": "Plan usage: EXHAUSTED (the week or the 5-hour window is almost used up).",
}
# the only fixed lines that may ring him: something of the hub's is broken and nobody else tells him. A line that is not listed here,
# a new one included, is read in the room and in the digest.
SHARED_OUTAGE = frozenset(
    {"public_exposure_failed", "email_bridge_auth", "slack_ring_expired", "slack_reply_dropped"}
)
_HOST = re.compile(r"[a-z][a-z0-9-]{0,39}")


async def _insert(
    c: aiosqlite.Connection,
    room: str,
    text: str,
    data: dict[str, Any],
    at: str | None,
    expires: bool = True,
) -> int:
    cur = await c.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at, expires_at)"
        " VALUES (?, ?, 'system', 'system', ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', ?, ?))",
        # a NULL modifier gives NULL: the line never expires (the daily digest)
        (
            new_id(),
            room,
            text,
            json.dumps(data),
            at or now(),
            at or now(),
            f"+{KEEP_DAYS} days" if expires else None,
        ),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


async def insert_shared(
    c: aiosqlite.Connection,
    alert: str,
    *,
    at: str | None = None,
    told_owner: str | None = None,
    host: str | None = None,
    span: tuple[datetime, datetime] | None = None,
) -> int:
    """A fixed line in #ops, inside the caller's transaction. An unknown key raises: there is no free text here. The two things that
    may be added are typed: the id of a machine (`host`) and a time from and to (`span`).
    `told_owner` = the subject of the owner notice the caller raised for the same event: this line then never pushes him."""
    text, data = SHARED_TEXT[alert], {"alert": alert}
    if host is not None:
        if not _HOST.fullmatch(host):
            raise ValueError("not a machine id")
        text, data["host"] = f"{text} Machine: {host}.", host
    if span is not None:
        text = f"{text} From {timefmt.w12(span[0])} to {timefmt.w12(span[1])}."
    seq = await _insert(c, OPS_ROOM, text, data, at)
    if attention.ON:
        rings = alert in SHARED_OUTAGE and not told_owner
        await attention.record(
            c,
            seq,
            attention.INTERRUPT if rings else attention.REPORT,
            told_owner or f"ops:{alert}",
            None,
            at or now(),
            source=attention.HUB if rings else None,  # its own reserve: never behind agents
        )
    return seq


async def say_shared(db: Database, notifier: Any, alert: str) -> None:
    """One fixed line in #ops, on its own. Never raises: saying something must not take the hub down."""
    try:
        async with db.write() as c:
            seq = await insert_shared(c, alert)
    except Exception:
        log.warning("%s not posted", alert, exc_info=False)
        return
    await published(notifier, OPS_ROOM, seq)


async def dispatch_owner(
    c: aiosqlite.Connection,
    text: str,
    data: dict[str, Any],
    *,
    cls: str,  # TASK-244: how much this may interrupt him, a constant of the CALLER'S CODE, never read from data
    subject: str | None = None,
    deadline: str | None = None,
    ring: bool = False,
    pushed_at: str | None = None,  # something outside the hub already rang him (the hub-down alarm)
    source: str
    | None = None,  # the agent whose action raised it: it gets a limited share of the day's pushes
    at: str | None = None,
    expires: bool = True,
) -> int | None:
    """THE way anything is put before Ayman, inside the caller's transaction: his own system DM, and with the attention
    dispatcher on, its class. None (and a log line) on a hub with no owner agent: never sent anywhere else instead."""
    async with c.execute("SELECT 1 FROM agents WHERE id=?", (OWNER,)) as cur:
        if await cur.fetchone() is None:
            log.warning("no owner agent: system notice %s not posted", data.get("alert"))
            return None
    await _ensure_dm(c, "system", OWNER)
    seq = await _insert(c, OWNER_ROOM, text, data, at, expires)
    if attention.ON:
        await attention.record(
            c,
            seq,
            cls,
            subject or str(data.get("alert") or f"line:{seq}"),
            deadline,
            at or now(),
            ring=ring,
            pushed_at=pushed_at,
            source=source,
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


async def published(notifier: Any, room: str, seq: int | None, to: str | None = None) -> None:
    """After commit: tell the delivery layer (`to`: the agent an `insert_agent` line is for, so its open long-poll returns). The row is
    already there, so a failure here is not one."""
    if notifier is None or seq is None:
        return
    with contextlib.suppress(Exception):
        await notifier.publish(room, seq, [OWNER] if room == OWNER_ROOM else [to] if to else [])


async def notify_owner(
    db: Database,
    notifier: Any,
    text: str,
    data: dict[str, Any],
    *,
    cls: str,
    subject: str | None = None,
    deadline: str | None = None,
    ring: bool = False,
    pushed_at: str | None = None,
    source: str | None = None,
    at: str | None = None,
    first: Callable[[aiosqlite.Connection], Awaitable[bool]] | None = None,
) -> int | None:
    """`first` runs in the notice's own transaction, before it: whether it is still to be told, and the mark that it was. False =
    it is not (whatever `first` wrote stays). So two callers at the same moment tell once, and one that fails leaves no mark."""
    if agent := attention.unread_agent(subject or ""):  # its machine may be the whole reason
        from hub.machines import service as machines

        text += await machines.away_line(db, agent)
    async with db.write() as c:
        if first is not None and not await first(c):
            return None
        seq = await dispatch_owner(
            c,
            text,
            data,
            cls=cls,
            subject=subject,
            deadline=deadline,
            ring=ring,
            pushed_at=pushed_at,
            source=source,
            at=at,
        )
    await published(notifier, OWNER_ROOM, seq)
    return seq
