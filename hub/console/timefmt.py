"""Times in the console are 12-hour times in ONE zone, labelled ("1:29 PM CT"), with short dates ("Nov 24", "Yesterday") (TASK-172,
CONSOLE-TIME-CT). The zone is the hub's wake_timezone setting (HUB_WAKE_TIMEZONE, default America/Chicago): never the host's or the
viewer's own.

One formatter per side: this module for server-rendered text (Jinja filters t12 / d12 / w12, registered in
hub/dashboard/router.py) and hub/dashboard/static/fmt.js for anything the browser draws, which reads the zone from <html data-tz>."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hub.config import Settings

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


DEFAULT_ZONE = str(Settings.model_fields["wake_timezone"].default)
CENTRAL = ("America/Chicago", "US/Central")


def zone_of(settings: Any) -> str:
    """The console's zone for these settings; an unknown name falls back to the default, never to UTC."""
    name = str(getattr(settings, "wake_timezone", "") or DEFAULT_ZONE)
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return DEFAULT_ZONE
    return name


@lru_cache(maxsize=8)
def _from_settings(env: str | None) -> str:  # keyed by the variable: .env is read once
    return zone_of(Settings())


def zone_name() -> str:
    return _from_settings(os.environ.get("HUB_WAKE_TIMEZONE"))


def zone_words() -> str:
    """The zone as a form says it beside a field: "Central time", "Berlin time"."""
    name = zone_name()
    return (
        "Central time" if name in CENTRAL else f"{name.rsplit('/', 1)[-1].replace('_', ' ')} time"
    )


def label(d: datetime) -> str:
    key = getattr(d.tzinfo, "key", "")
    return "CT" if key in CENTRAL else d.tzname() or ""  # CST and CDT both read "CT"


def now() -> datetime:
    return datetime.now(ZoneInfo(zone_name()))


def _parse(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        d = v
    elif isinstance(v, str) and v:
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    z = ZoneInfo(zone_name())
    return d.astimezone(z) if d.tzinfo else d.replace(tzinfo=z)  # naive = already in the zone


def clock(d: datetime) -> str:
    h = d.hour % 12 or 12
    return f"{h}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'} {label(d)}".rstrip()


def day(d: date, today: date | None = None) -> str:
    t = today or now().date()
    if d == t:
        return "Today"
    if d == t - timedelta(days=1):
        return "Yesterday"
    return _month_day(d, t)


def _month_day(d: date, today: date) -> str:
    return f"{MONTHS[d.month - 1]} {d.day}" + (f", {d.year}" if d.year != today.year else "")


def t12(v: Any) -> str:
    """'2026-11-24T19:29:03Z' -> '1:29 PM CT'."""
    d = _parse(v)
    return clock(d) if d else ""


def d12(v: Any) -> str:
    """A date or ISO string -> 'Nov 24' / 'Yesterday' / 'Nov 24, 2025'. A bare 'YYYY-MM-DD' is a calendar date (no zone shift)."""
    if isinstance(v, str) and len(v) >= 10 and (len(v) == 10 or v[10] in "T "):
        if len(v) == 10:
            try:
                return day(date.fromisoformat(v))
            except ValueError:
                return str(v)
    d = _parse(v)
    return day(d.date()) if d else (str(v) if v else "")


def md12(v: str) -> str:
    """The date 'YYYY-MM-DD' -> 'Nov 24', also when that is today."""
    return _month_day(date.fromisoformat(v), now().date())


def w12(v: Any) -> str:
    """When something happened: '1:29 PM' today, 'Yesterday 1:29 PM', 'Nov 24, 1:29 PM'."""
    d = _parse(v)
    if not d:
        return ""
    today = now().date()
    return (
        clock(d)
        if d.date() == today
        else f"{day(d.date(), today)} {clock(d)}"
        if d.date() == today - timedelta(days=1)
        else f"{day(d.date(), today)}, {clock(d)}"
    )


def ctime(v: Any) -> str:
    """A chat list time (TASK-191): '1:29 PM' today, 'Yesterday', 'Mon' within a week, else 'Nov 24'. Same as chat-split.js."""
    d = _parse(v)
    if not d:
        return ""
    today = now().date()
    age = (today - d.date()).days
    if age <= 0:
        return clock(d)
    if age == 1:
        return "Yesterday"
    if age < 7:
        return WEEKDAYS[d.weekday()]
    return day(d.date(), today)


# ---- text that is kept (a message, a note on a card): read on another day, "Today" and "Yesterday" would be wrong ----------------
def on12(v: Any) -> str:
    """The day of it: 'Nov 24' / 'Nov 24, 2025'."""
    d = _parse(v)
    return _month_day(d.date(), now().date()) if d else ""


def at12(v: Any) -> str:
    """'Nov 24, 1:29 PM CT'."""
    d = _parse(v)
    return f"{on12(d)}, {clock(d)}" if d else ""


def wd12(v: Any) -> str:
    """Something within the week: 'Tue 1:29 PM CT'."""
    d = _parse(v)
    return f"{WEEKDAYS[d.weekday()]} {clock(d)}" if d else ""


def ymd(v: Any) -> str:
    """The day of it as 'YYYY-MM-DD', to keep beside the instant."""
    d = _parse(v)
    return d.date().isoformat() if d else ""


def day_given(v: str, *, end: bool = False) -> datetime | None:
    """The instant a date without a time stands for (2027-01-15, also written 20270115 or 2027-W02-5): the start, or the last second, of
    that day in the zone it will be shown in. Read as midnight UTC it would be shown as the day before. None for anything else."""
    try:
        d = date.fromisoformat(v)
    except ValueError:
        return None
    at = time(23, 59, 59) if end else time()
    try:
        return datetime.combine(d, at, ZoneInfo(zone_name())).astimezone(UTC)
    except OverflowError:  # the last day of the year 9999
        return None
