"""Schedule windows: wall-clock times in a time zone, possibly across midnight; manual switches against them."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.rules import schedule as s

CHI = "America/Chicago"
NIGHT = s.Window(frozenset(range(7)), "23:00", "08:00", CHI)
WORK = s.Window(frozenset(range(5)), "09:00", "17:00", CHI)


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_a_window_across_midnight_belongs_to_the_day_it_starts():
    friday_only = s.Window(frozenset({4}), "23:00", "08:00", CHI)
    # 2026-11-27 is a Friday; Chicago is UTC-6
    assert friday_only.contains(at("2026-11-28T05:00:00"))  # Fri 23:00
    assert friday_only.contains(at("2026-11-28T13:59:00"))  # Sat 07:59
    assert not friday_only.contains(at("2026-11-28T14:00:00"))  # Sat 08:00
    assert not friday_only.contains(at("2026-11-27T13:00:00"))  # Fri 07:00 (Thursday's night)
    assert friday_only.end_of(at("2026-11-28T05:00:00")) == at("2026-11-28T14:00:00")


def test_dst_days_keep_wall_clock_times():
    night = s.Window(frozenset(range(7)), "23:00", "08:00", CHI)
    # 2027-03-14: clocks jump 02:00 -> 03:00. The window starts at UTC-6 and ends at UTC-5: 8 hours, not 9.
    assert night.contains(at("2027-03-14T05:00:00"))
    assert night.end_of(at("2027-03-14T05:00:00")) == at("2027-03-14T13:00:00")
    # 2026-11-01: clocks fall back; the same window is 10 hours
    assert night.end_of(at("2026-11-01T04:00:00")) == at("2026-11-01T14:00:00")
    # a start that does not exist on the jump day still opens and closes once
    odd = s.Window(frozenset(range(7)), "02:30", "04:00", CHI)
    assert odd.contains(at("2027-03-14T08:45:00"))
    assert not odd.contains(at("2027-03-14T09:00:00"))


def test_boundaries_and_the_next_one():
    assert s.next_boundary([WORK], at("2026-11-27T16:00:00")) == at(
        "2026-11-27T23:00:00"
    )  # Fri 17:00
    assert s.next_boundary([WORK], at("2026-11-27T23:00:00")) == at(
        "2026-11-30T15:00:00"
    )  # Mon 09:00
    assert s.next_boundary([], at("2026-11-27T23:00:00")) is None


@pytest.mark.parametrize(
    ("a", "b", "clash"),
    [
        (NIGHT, WORK, False),
        (WORK, s.Window(frozenset({0}), "16:59", "18:00", CHI), True),
        (WORK, s.Window(frozenset({0}), "17:00", "18:00", CHI), False),  # they touch
        (WORK, s.Window(frozenset({5, 6}), "09:00", "17:00", CHI), False),
        (
            s.Window(frozenset({6}), "23:00", "08:00", CHI),
            s.Window(frozenset({0}), "07:00", "09:00", CHI),
            True,
        ),
        (WORK, s.Window(frozenset({0}), "09:00", "10:00", "Europe/London"), False),
        (
            WORK,
            s.Window(frozenset({0}), "15:30", "16:00", "Europe/London"),
            True,
        ),  # 09:30-10:00 in Chicago
    ],
)
def test_overlap(a, b, clash):
    assert s.overlaps(a, b, at("2026-11-27T00:00:00")) is clash
    assert s.overlaps(b, a, at("2026-11-27T00:00:00")) is clash


def test_bad_windows_are_refused():
    for days, start, end, tz in [
        (set(), "09:00", "10:00", CHI),
        ({7}, "09:00", "10:00", CHI),
        ({0}, "9:00", "10:00", CHI),
        ({0}, "09:00", "24:00", CHI),
        ({0}, "09:00", "09:00", CHI),
        ({0}, "09:00", "10:00", "Mars/Base"),
        ({0}, "09:00", "10:00", "../etc/passwd"),
    ]:
        with pytest.raises(ValueError):
            s.Window(frozenset(days), start, end, tz)
