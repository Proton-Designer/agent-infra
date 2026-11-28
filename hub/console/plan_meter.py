"""PLAN-METER on the console: what hub.delivery.plan says, worded for a person. Empty while quota-aware delivery is off or
nothing has ever been reported."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hub.console import service as svc
from hub.console.text import reveal
from hub.db.conn import Database
from hub.delivery import plan

OTHER_HOURS = 24  # another account is shown while it has reported within this
CHIP = {"NORMAL": "Normal", "CONSERVE": "Conserve", "EXHAUSTED": "Exhausted", "UNKNOWN": "Unknown"}


def _when(ts: str, zone: ZoneInfo, now: datetime) -> str:
    at = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(zone)
    clock = f"{at.hour % 12 or 12}:{at:%M} {at:%p}"
    return clock if at.date() == now.astimezone(zone).date() else f"{at:%a} {clock}"


def _pace(points: int | None) -> str:
    if points is None:
        return ""
    if points == 0:
        return "on pace"
    n = abs(points)
    return f"{'ahead of' if points > 0 else 'behind'} pace by {n} point{'' if n == 1 else 's'}"


async def meters(
    db: Database, app_state: Any, zone: ZoneInfo, now: datetime | None = None
) -> list[dict[str, Any]]:
    if not app_state.settings.quota_aware:
        return []
    now = now or datetime.now(UTC)
    recent = now - timedelta(hours=OTHER_HOURS)
    out = []
    for account in await plan.accounts(db):
        u = await plan.usage(db, account, now)
        seen = u["captured_at"]
        if account != plan.DEFAULT_ACCOUNT and (
            seen is None or datetime.fromisoformat(seen.replace("Z", "+00:00")) < recent
        ):
            continue
        five, week = u["five_hour"], u["seven_day"]
        out.append(
            {
                "account": reveal(account),
                "state": u["state"],
                "chip": CHIP[u["state"]],
                "updated": f"updated {svc.ago(seen, now)} ago" if seen else "never reported",
                "five": five and {**five, "resets": _when(five["resets_at"], zone, now) if five["resets_at"] else ""},
                "week": week
                and {
                    **week,
                    "resets": _when(week["resets_at"], zone, now),
                    "pace": _pace(week["ahead_points"]),
                    "spark": await plan.sparkline(db, account, week["resets_at"]),
                },
            }
        )  # fmt: skip
    return sorted(out, key=lambda m: m["account"] != plan.DEFAULT_ACCOUNT)
