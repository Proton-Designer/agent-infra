"""PLAN-METER on the console: what hub.delivery.plan says, worded for a person. Empty while quota-aware delivery is off. Every
account of `plan_accounts` has its place, with or without a reading; another one is shown while it reports. With no fresh reading it says the last one and when it was taken (PLAN-LAST-KNOWN); a window
that has reset since then has no figure."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hub.console import service as svc
from hub.console import timefmt
from hub.console.text import reveal
from hub.db.conn import Database
from hub.delivery import plan

OTHER_HOURS = 24  # another account is shown while it has reported within this
TOO_EARLY_S = 12 * 3600  # less of the week than this says nothing about the rest of it
WARN_PCT = 90
CHIP = {"NORMAL": "Normal", "CONSERVE": "Conserve", "EXHAUSTED": "Exhausted", "UNKNOWN": "Unknown"}


def _when(ts: str, zone: ZoneInfo, now: datetime) -> str:
    at = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(zone)
    clock = timefmt.clock(at)
    return clock if at.date() == now.astimezone(zone).date() else f"{at:%a} {clock}"


def _pace(points: int | None) -> str:
    if points is None:
        return ""
    if points == 0:
        return "on even pace"
    n = abs(points)
    said = f"{n} point{'' if n == 1 else 's'}"
    return f"{said} over even pace" if points > 0 else f"{said} under even pace (room to spare)"


def _figure(f: dict[str, Any] | None, zone: ZoneInfo, now: datetime) -> dict[str, Any] | None:
    """One window's figure with its reset in words; `gone` = that window has reset since the figure was read."""
    if f is None:
        return None
    at = f["resets_at"]
    return {
        **f,
        "resets": _when(at, zone, now) if at else "",
        "gone": bool(at) and datetime.fromisoformat(at.replace("Z", "+00:00")) <= now,
    }


def projection(used: float, resets_at: str, zone: ZoneInfo, now: datetime) -> dict[str, Any]:
    """The week at its average daily rate so far: where it ends at the reset, and what a day may still cost."""
    left = max(
        0.0, (datetime.fromisoformat(resets_at.replace("Z", "+00:00")) - now).total_seconds()
    )
    elapsed = max(0.0, plan.WEEK_S - left)
    if elapsed < TOO_EARLY_S:
        return {"text": "Too early to project", "hot": False}
    end = used * plan.WEEK_S / elapsed
    shown = ">100%" if round(end) > 100 else f"~{round(end)}%"
    text = f"On pace for {shown} by {_when(resets_at, zone, now)}"
    spare = max(0.0, 100 - used)
    if not spare:
        return {"text": f"{text} · nothing left until then", "hot": True}
    if left < 86400:  # a daily figure for part of a day would promise more than is left
        text += f" · room for ~{round(spare)}% until then"
    else:
        text += f" · room for ~{round(spare * 86400 / left)}% a day"
    if end > 100:  # when the same rate reaches 100%: before the reset
        out = (now + timedelta(seconds=spare * elapsed / used)).astimezone(zone)
        today = out.date() == now.astimezone(zone).date()
        text += f" · would run out ~{'today' if today else f'{out:%a}'}"
    return {"text": text, "hot": round(end) >= WARN_PCT}


async def meters(
    db: Database, app_state: Any, zone: ZoneInfo, now: datetime | None = None
) -> list[dict[str, Any]]:
    if not app_state.settings.quota_aware:
        return []
    now = now or datetime.now(UTC)
    recent = now - timedelta(hours=OTHER_HOURS)
    out = []
    names = dict(
        (label.strip(), name.strip() or label.strip())
        for label, _, name in (x.partition("=") for x in app_state.settings.plan_accounts)
    )
    reported = await plan.accounts(db)
    for account in [*names, *(a for a in reported if a not in names)]:
        name = reveal(names.get(account, account))
        if account not in reported:
            out.append(
                {"account": reveal(account), "name": name, "missing": True, "stale": False,
                 "signin": account != plan.DEFAULT_ACCOUNT}
            )  # fmt: skip
            continue
        u = await plan.usage(db, account, now)
        seen = u["captured_at"]
        if account not in names and (
            seen is None or datetime.fromisoformat(seen.replace("Z", "+00:00")) < recent
        ):
            continue
        shown, stale = u, False
        if seen and u["age_s"] > plan.STALE_S:  # what was said at the moment of the last reading
            shown = await plan.usage(
                db, account, datetime.fromisoformat(seen.replace("Z", "+00:00"))
            )
            stale = bool(shown["five_hour"] or shown["seven_day"])
        five, week = _figure(shown["five_hour"], zone, now), _figure(shown["seven_day"], zone, now)
        if week and not stale:  # pace and projection speak of now: not from an old figure
            points = week[
                "ahead_points"
            ]  # words only where they say something: ahead of pace, or a week that will not last
            week["pace"] = _pace(points) if points is not None and points > 0 else ""
            said = projection(week["used_pct"], week["resets_at"], zone, now)
            week["projection"] = said if said["hot"] else None
        out.append(
            {
                "account": reveal(account),
                "name": name,
                "missing": False,
                "state": u["state"],
                "stale": stale,
                "chip": "Last known"
                if stale
                else "No 5-hour figure"
                if u["state"] == plan.UNKNOWN and "five_hour" in u["not_reported"]
                else CHIP[u["state"]],
                "no_five": "five_hour" in shown["not_reported"],
                "no_week": "seven_day" in shown["not_reported"],
                "updated": f"updated {svc.ago(seen, now)} ago" if seen else "never reported",
                "seen": seen,
                "seen_at": _when(seen, zone, now) if seen else "",
                "ago": svc.ago(seen, now),
                "five": five,
                "week": week,
            }
        )  # fmt: skip
    return out
