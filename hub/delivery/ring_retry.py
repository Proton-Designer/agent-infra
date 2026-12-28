"""The retry schedule shared by the wake dispatcher (email, webhook, github_comment) and the Slack ring (RING-RETRY-BACKOFF), and
the leading-edge room bundling shared by the wake dispatcher and the wake ladder (ROOM-RING-BUNDLE)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hub.messages import reserved

DEFAULT_SCHEDULE_S: tuple[float, ...] = (180.0, 600.0, 1200.0)
MAX_STEPS = 10
GRACE_S = 300.0  # the lapse alert waits this long after the last scheduled retry


def parse_schedule(text: str | None, legacy_after_s: float | None = None) -> tuple[float, ...]:
    """`180,600,1200` -> seconds after the newest ring at which an unread ring is rung again. Empty/`0` = no retries.
    HUB_RING_RETRY_AFTER_S (the single retry of RING-RETRY) still works as a one-step schedule when no schedule is given.
    Raises ValueError on anything that is not a rising list of positive numbers."""
    if text is None or not text.strip():
        if legacy_after_s is None:
            return DEFAULT_SCHEDULE_S
        return (float(legacy_after_s),) if legacy_after_s > 0 else ()
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if parts == ["0"]:
        return ()
    steps = tuple(float(p) for p in parts)
    if (
        not steps
        or len(steps) > MAX_STEPS
        or any(s <= 0 for s in steps)
        or list(steps) != sorted(set(steps))
    ):
        raise ValueError(
            "HUB_RING_RETRY_SCHEDULE_S must be a rising list of seconds, e.g. 180,600,1200 (0 = off)"
        )
    return steps


def from_env(env: Mapping[str, str]) -> tuple[float, ...]:
    legacy = env.get("HUB_RING_RETRY_AFTER_S")
    try:
        return parse_schedule(
            env.get("HUB_RING_RETRY_SCHEDULE_S"), float(legacy) if legacy else None
        )
    except ValueError:
        return DEFAULT_SCHEDULE_S  # a typo must not switch the doorbell's safety net off


def lapse_after_s(schedule: tuple[float, ...], base: float) -> float:
    """The lapse alert comes after the last scheduled retry has had its chance."""
    return max(base, schedule[-1] + GRACE_S) if schedule else base


def parse_schedule_or_default(text: str | None, legacy_after_s: float | None) -> tuple[float, ...]:
    try:
        return parse_schedule(text, legacy_after_s)
    except ValueError:
        return DEFAULT_SCHEDULE_S


BUNDLE_KEY = "ring_bundle_s"  # hub_state; `ring_bundle_s:<agent id>` overrides it for one agent; 0 = ring at once
DEFAULT_BUNDLE_S = 120.0
MAX_BUNDLE_S = 3600.0
OWNER = "ayman"


async def bundle_s(db: Any, agent_id: str) -> float:
    """How long after a room ring further room messages for this agent are collected: its own setting, else the hub's, else 120 s. A value that is
    not a number from 0 to 3600 is ignored. The owner's own wake is never bundled."""
    if agent_id == OWNER:
        return 0.0
    for key in (f"{BUNDLE_KEY}:{agent_id}", BUNDLE_KEY):
        row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
        if row is None:
            continue
        try:
            value = float(row["value"])
        except ValueError:
            continue
        if 0 <= value <= MAX_BUNDLE_S:
            return value
    return DEFAULT_BUNDLE_S


WINDOW_KEY = "ring_bundle_window"  # hub_state `<key>:<agent id>` = "start,end,wake_log id" of its open window
PENDING = "pending"  # wake_log error of a wake handed to a node whose answer is not in yet


async def window(db: Any, agent_id: str) -> tuple[float, float] | None:
    """The window the agent's last room ring opened (it may be over). None when that ring did not go out: a send that failed,
    also later (a node that refused or never answered), collects nothing."""
    row = await db.fetchone(
        "SELECT value FROM hub_state WHERE key=?", (f"{WINDOW_KEY}:{agent_id}",)
    )
    if row is None:
        return None
    try:
        first, last, wid = row["value"].split(",")
        start, end = float(first), float(last)
    except ValueError:
        return None
    sent = await db.fetchone("SELECT ok, error FROM wake_log WHERE id=?", (wid,))
    if sent is None or not (sent["ok"] or sent["error"] == PENDING):
        return None
    return start, end


async def rings_at_once(db: Any, seq: int, agent_id: str) -> bool:
    """A message that is never collected: a DM, the owner's own, requires_ack, @everyone, sent with `now`, or a directive."""
    row = await db.fetchone(
        "SELECT m.*, r.kind AS rkind FROM messages m JOIN rooms r ON r.id=m.room_id WHERE m.seq=?",
        (seq,),
    )
    if row is None:
        return True
    if row["rkind"] == "dm" or row["sender_id"] == OWNER or row["requires_ack"]:
        return True
    if row["everyone"] or row["ring_now"]:
        return True
    directive = await db.fetchone(
        f"SELECT 1 FROM messages m WHERE m.seq=:seq AND {reserved.directive_sql(':me')}",  # noqa: S608 (fixed text)
        {"seq": seq, "me": agent_id},
    )
    return directive is not None
