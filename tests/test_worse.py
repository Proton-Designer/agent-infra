"""Phase 9: "got worse" is said for one clear worsening and not for a noisy week. Made-up days."""

from __future__ import annotations

from datetime import date, timedelta

from hub.machines.worse import worse

TODAY = date(2027, 3, 1)


def days(n: int, value, key=("answers_ms", "ready")) -> list[dict]:
    """`n` lines up to yesterday; `value(ago)` with ago = 0 for the newest."""
    out = []
    for ago in range(n):
        v = value(ago)
        row: dict = {"day": (TODAY - timedelta(days=ago + 1)).isoformat()}
        if v is not None:
            row[key[0]] = {key[1]: v}
        out.append(row)
    return out


def keys(rows: list[dict]) -> list[str]:
    return [w.key for w in worse(rows, TODAY)]


def test_one_clear_worsening_is_said_once_with_both_figures():
    (got,) = worse(days(60, lambda ago: 900 if ago < 12 else 100), TODAY)
    assert got.key == "answers" and "900 ms" in got.said and "100 ms" in got.said


def test_a_noisy_week_under_the_floor_or_too_short_says_nothing():
    assert keys(days(60, lambda ago: 900 if ago in (2, 5, 9) else 100)) == []  # spikes
    assert keys(days(60, lambda ago: 250 if ago < 12 else 20)) == []  # under 300 ms
    assert keys(days(60, lambda ago: 400 if ago < 12 else 350)) == []  # not 1.5 times
    assert keys(days(60, lambda ago: 900 if ago < 5 else 100)) == []  # not yet 3 days running
    assert keys(days(12, lambda ago: 900 if ago < 9 else 100)) == []  # too little before


def test_a_missing_number_is_neither_good_nor_bad():
    assert keys(days(60, lambda ago: None if ago < 12 else 100)) == []
    assert keys(days(60, lambda ago: None if ago % 3 == 0 else (900 if ago < 14 else 100))) == [
        "answers"
    ]
    old = days(60, lambda ago: 900 if ago < 12 else 100)[3:]
    assert keys(old) == []  # nothing measured for days
    assert worse([{"day": "x"}, {}, {"day": "2027-02-28", "answers_ms": "?"}], TODAY) == []


def test_each_service_has_its_own_memory():
    rows = days(60, lambda ago: 700 if ago < 12 else 150, ("memory_each_mb", "hub"))
    assert keys(rows) == ["memory-hub"]
