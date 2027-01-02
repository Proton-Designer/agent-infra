"""The one rule for when an alarm may speak (hub_teams/say_once.py), without a hub or a host."""

from __future__ import annotations

import pytest

from hub_teams.say_once import QUIET_S, SETTLED_S, bad, good, often

T = 1e9
TOLD = {"at": T, "level": 1, "owed": 1}


def test_the_first_time_and_only_worse_is_told_within_six_hours():
    first = bad({}, T)
    assert first.tell and first.record == TOLD
    assert not bad(TOLD, T + QUIET_S - 1).tell
    worse = bad(TOLD, T + 60, level=2)
    assert worse.tell and not bad(worse.record, T + 120, level=1).tell


def test_a_good_look_forgets_nothing_and_what_lasts_is_told_once():
    after = good(TOLD, T + 60).record
    back = bad(after, T + 120)
    assert not back.tell and back.record["n"] == 1
    assert bad(back.record, T + QUIET_S).tell  # not told yet, and still so
    assert not bad(TOLD, T + 50 * QUIET_S).tell and bad(TOLD, T + 10, remind=10).tell


def test_an_all_clear_needs_something_told_fifteen_good_minutes_and_six_hours_since_the_last():
    assert good({}, T) == (False, {}, 1, 0.0)
    r = good(TOLD, T).record
    assert not good(r, T + SETTLED_S - 1).tell
    clear = good(r, T + SETTLED_S)
    assert clear.tell and clear.since == T and not good(clear.record, T + 9 * QUIET_S).tell
    again = bad(clear.record, T + SETTLED_S + 60)  # he was just told that it is fine
    assert again.tell
    r = good(again.record, T + 2000).record
    assert not bad(r, T + 2100).tell  # and now he was not
    assert not good(r, T + 2000 + SETTLED_S).tell
    assert good(r, T + SETTLED_S + QUIET_S).tell


def test_an_alarm_without_an_all_clear_stays_quiet_however_long_it_was_good():
    r = good(good(TOLD, T, clear=False).record, T + 9000, clear=False)
    assert not r.tell and not bad(r.record, T + 9001).tell


def test_events_are_counted_while_nothing_is_said():
    record = bad({}, T, event=True).record
    for k in range(1, 12):
        said = bad(record, T + k * 60, event=True)
        assert not said.tell
        record = said.record
    said = bad(record, T + QUIET_S, event=True)
    assert said.tell and (said.times, said.since) == (12, T + 60)
    assert often(said, "5:10 AM") == " It happened 12 times since 5:10 AM."
    assert often(bad({}, T, event=True), "5:10 AM") == ""


@pytest.mark.parametrize("record", [None, [], "x", {"at": "x"}, {"at": T + 86400}, {"level": 3}, {"owed": 1}])  # fmt: skip
def test_a_damaged_record_or_one_from_a_clock_that_was_ahead_never_silences(record):
    assert bad(record, T).tell and not good(record, T).tell


def test_a_record_of_an_older_version_still_holds():
    assert not bad({"at": T}, T + 60, level=3).tell and bad({"at": T}, T + 86400, remind=86400).tell
