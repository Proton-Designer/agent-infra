"""PLAN-RESET: Ayman resets his usage mid-week; the week's reset time does not change, so "the highest of the window speaks" kept the
pre-reset 94 for ever (prod, 2026-12-04: eng1/eng2 94 at 04:49Z, six sessions at 4 at 19:03Z, same seven_day_resets_at, console said 94)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.delivery import plan

NOW = datetime(2026, 12, 4, 19, 5, tzinfo=UTC)
WEEK_END = "2026-12-07T04:00:00.000Z"


def iso(h: float) -> str:
    return (NOW + timedelta(hours=h)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def row(
    agent: str,
    week: float | None,
    five: float,
    five_end_h: float,
    captured_h: float,
    week_end: str = WEEK_END,
) -> dict[str, Any]:
    """A session's reading: its 5-hour window ends `five_end_h` hours from NOW; captured `captured_h` hours from NOW (negative = ago)."""
    return {
        "agent_id": agent,
        "five_hour_pct": five,
        "five_hour_resets_at": iso(five_end_h),
        "seven_day_pct": week,
        "seven_day_resets_at": week_end,
        "captured_at": iso(captured_h),
    }


def week_of(rows: list[dict[str, Any]]) -> float | None:
    return plan.window(rows, "seven_day_pct", "seven_day_resets_at", NOW)[0]


def five_of(rows: list[dict[str, Any]]) -> float | None:
    return plan.window(rows, "five_hour_pct", "five_hour_resets_at", NOW)[0]


# the prod shape: two sessions whose last request was in an old 5-hour window (94), the rest in the current one (4)
OLD94 = [row("eng1", 94, 40, -9.0, -14.0), row("eng2", 94, 40, -9.0, -14.0)]
NEW4 = [
    row("lead", 4, 11, 0.25, -0.05),
    row("ulm1", 4, 16, 0.25, -0.03),
    row("ulm2", 4, 16, 0.25, -0.03),
]


def test_a_reset_in_mid_week_shows_the_new_figure_not_the_old_highest():
    assert week_of(OLD94 + NEW4) == 4  # was 94 for ever


def test_a_lone_stale_low_reading_does_not_lower_the_meter():
    active = [row("a", 60, 30, 0.25, -0.05), row("b", 61, 31, 0.25, -0.04)]
    stale_low = [
        row("librarian", 2, 14, -8.0, -9.0)
    ]  # an old 5-hour window: a session that went quiet
    assert week_of(active + stale_low) == 61


def test_a_stale_94_from_an_idle_session_after_the_reset_does_not_bring_94_back():
    # the idle sessions redraw their status line: captured_at is FRESH, the figure is from their last (old) response
    redrawn = [row("eng1", 94, 40, -9.0, -0.01), row("eng2", 94, 40, -9.0, -0.01)]
    assert week_of(redrawn + NEW4) == 4


def test_ordinary_growth_still_shows_the_highest_and_an_idle_old_lower_figure_does_not_lower_it():
    rows = [
        row("a", 50, 20, 0.25, -0.1),
        row("b", 52, 22, 0.25, -0.05),
        row("idle", 40, 10, -9.0, -0.01),
    ]
    assert week_of(rows) == 52


def test_inside_one_five_hour_window_one_lower_reading_is_not_believed_but_two_sessions_agreeing_are():
    base = [
        row("hi", 94, 40, 0.25, -3.0)
    ]  # the pre-reset peak: same 5-hour window as the readings after the reset
    one = base + [row("x", 4, 3, 0.25, -0.5)]
    assert week_of(one) == 94  # a lone lower figure may be an idle session: ambiguous, not believed
    two = one + [row("y", 5, 4, 0.25, -0.4)]
    assert (
        week_of(two) == 5
    )  # two distinct sessions, captured after the peak: a reset (the higher of the two speaks)
    same_session_twice = base + [row("x", 4, 3, 0.25, -0.5)]
    assert week_of(same_session_twice) == 94


def test_the_five_hour_figure_follows_the_same_rule_inside_its_window():
    rows = [row("hi", 4, 95, 0.25, -3.0), row("x", 4, 2, 0.25, -0.5), row("y", 4, 3, 0.25, -0.4)]
    assert five_of(rows) == 3  # the 5-hour usage was reset too: two sessions agree
    assert five_of(rows[:2]) == 95


def test_a_week_that_has_reset_or_no_reading_is_still_none_and_other_windows_are_untouched():
    gone = [row("a", 50, 20, 0.25, -0.1, week_end="2026-12-04T10:00:00.000Z")]  # its week ended
    assert week_of(gone) is None
    assert week_of([]) is None


def test_two_sessions_stamping_one_five_hour_window_a_second_apart_both_speak():
    """prod shape from the review: the real 45 was shown as 41 because only the later stamp of the same window spoke."""
    a = row("a", 45, 30, 0.25, -0.05)
    b = row("b", 41, 31, 0.25, -0.04)
    b["five_hour_resets_at"] = (
        (
            datetime.fromisoformat(a["five_hour_resets_at"].replace("Z", "+00:00"))
            + timedelta(seconds=0.8)
        )
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    assert week_of([a, b]) == 45
    far = row("c", 99, 10, -3.0, -0.01)  # a genuinely older window still does not speak
    assert week_of([a, b, far]) == 45
