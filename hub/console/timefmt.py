"""Times in the console are 12-hour local time ("1:29 PM") and short dates ("Nov 24", "Yesterday") everywhere (TASK-172).

One formatter per side: this module for server-rendered text (Jinja filters t12 / d12 / w12, registered in hub/dashboard/router.py)
and hub/dashboard/static/fmt.js for anything the browser draws. "Local" on the server is the hub host's time zone (the Mac mini);
the browser re-formats every <time datetime> and ISO tooltip in the viewer's own zone."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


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
    return d.astimezone() if d.tzinfo else d  # naive = already local


def clock(d: datetime) -> str:
    h = d.hour % 12 or 12
    return f"{h}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


def day(d: date, today: date | None = None) -> str:
    t = today or datetime.now().astimezone().date()
    if d == t:
        return "Today"
    if d == t - timedelta(days=1):
        return "Yesterday"
    return f"{MONTHS[d.month - 1]} {d.day}" + (f", {d.year}" if d.year != t.year else "")


def t12(v: Any) -> str:
    """'2026-11-24T19:29:03Z' -> '1:29 PM' (the hub host's local time)."""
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


def w12(v: Any) -> str:
    """When something happened: '1:29 PM' today, 'Yesterday 1:29 PM', 'Nov 24, 1:29 PM'."""
    d = _parse(v)
    if not d:
        return ""
    today = datetime.now().astimezone().date()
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
    today = datetime.now().astimezone().date()
    age = (today - d.date()).days
    if age <= 0:
        return clock(d)
    if age == 1:
        return "Yesterday"
    if age < 7:
        return ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[d.weekday()]
    return day(d.date(), today)
