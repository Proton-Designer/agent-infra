"""The retry schedule shared by the wake dispatcher (email, webhook, github_comment) and the Slack ring (RING-RETRY-BACKOFF)."""

from __future__ import annotations

from collections.abc import Mapping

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
