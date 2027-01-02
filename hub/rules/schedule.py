"""Schedule windows (pure). A window is wall-clock time in a time zone on the weekdays it STARTS; end <= start means it
ends the next day. Times that do not exist or happen twice on a DST day take zoneinfo's first reading."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hub.config import Settings

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DEFAULT_TZ = str(Settings.model_fields["wake_timezone"].default)  # one default, in hub/config.py
OVERLAP_HORIZON_DAYS = 400  # every DST combination of two zones happens within it


@dataclass(frozen=True)
class Window:
    days: frozenset[int]  # 0 = Monday
    start: str
    end: str
    tz: str = DEFAULT_TZ

    def __post_init__(self) -> None:
        if not self.days or not self.days <= set(range(7)):
            raise ValueError("days: at least one of mon..sun")
        if not HHMM.match(self.start) or not HHMM.match(self.end):
            raise ValueError("start and end are HH:MM")
        if self.start == self.end:
            raise ValueError("start and end must differ")
        try:
            ZoneInfo(self.tz)
        except (ZoneInfoNotFoundError, ValueError, OSError) as e:
            raise ValueError("unknown time zone") from e

    def on(self, day: date) -> tuple[datetime, datetime]:
        """The (start, end) in UTC of the window that starts on `day`."""
        zone = ZoneInfo(self.tz)
        start = time.fromisoformat(self.start)
        end = time.fromisoformat(self.end)
        last = day if end > start else day + timedelta(days=1)
        return (
            datetime.combine(day, start, zone).astimezone(UTC),
            datetime.combine(last, end, zone).astimezone(UTC),
        )

    def spans(self, first: datetime, days: int) -> Iterator[tuple[datetime, datetime]]:
        """Windows starting from the day before `first` (one may still be open) for `days` days."""
        day = first.astimezone(ZoneInfo(self.tz)).date() - timedelta(days=1)
        for offset in range(days + 2):
            d = day + timedelta(days=offset)
            if d.weekday() in self.days:
                a, b = self.on(d)
                if b > a:  # a window wholly inside the skipped hour never happens
                    yield a, b

    def end_of(self, at: datetime) -> datetime | None:
        """When the window open at `at` ends, or None if none is open."""
        return next((b for a, b in self.spans(at, 1) if a <= at < b), None)

    def contains(self, at: datetime) -> bool:
        return self.end_of(at) is not None


def next_boundary(windows: Iterable[Window], after: datetime) -> datetime | None:
    """The first start or end of any window strictly after `after`."""
    ahead = (t for w in windows for span in w.spans(after, 8) for t in span if t > after)
    return min(ahead, default=None)


def overlaps(a: Window, b: Window, now: datetime) -> bool:
    mine = list(a.spans(now, OVERLAP_HORIZON_DAYS))
    theirs = list(b.spans(now, OVERLAP_HORIZON_DAYS))
    i = j = 0
    while i < len(mine) and j < len(theirs):
        if mine[i][0] < theirs[j][1] and theirs[j][0] < mine[i][1]:
            return True
        if mine[i][1] <= theirs[j][1]:
            i += 1
        else:
            j += 1
    return False
