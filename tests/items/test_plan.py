"""What is said and when, without a database."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from hub.items import plan
from hub.items.store import Item, Result
from tests.items.conftest import TZ, local

NOW = local(12)
MIN = timedelta(minutes=1)
CALL = Item(
    id="i",
    kind="calendar",
    severity="critical",
    state="open",
    title="Blue Kite call",
    start_at=local(15),
    end_at=None,
    all_day=False,
    place=None,
    detail={},
    revision=1,
    told_revision=0,
    outcome=None,
    created_at=local(9),
)
ORDINARY = replace(CALL, severity="ordinary")


def slots(item, now=NOW, told_at=None, since=None):
    found = plan.reminders(item, now, TZ, told_at=told_at, watching_since=since)
    return [(n.slot, n.send_at) for n in found]


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (local(14, 59, day=9), []),  # more than 24 h ahead
        (local(15, day=9), [("60", local(14)), ("15", local(14, 45))]),
        (local(14, 10), [("60", local(14, 10)), ("15", local(14, 45))]),
        (local(14, 45), [("15", local(14, 45))]),
        (local(14, 46), [("15", local(14, 46))]),
        (local(15), []),
        (local(15, 1), []),
    ],
)
def test_critical_slots(now, expected):
    found = plan.reminders(CALL, now, TZ, told_at=None, watching_since=None)
    usable = [(n.slot, n.send_at) for n in found if n.send_at < n.expires_at]
    assert usable == expected


def test_the_first_slot_ends_where_the_second_begins():
    first, second = plan.reminders(CALL, NOW, TZ, told_at=None, watching_since=None)
    assert (first.expires_at, second.expires_at) == (local(14, 45), local(15))


def test_a_change_told_inside_a_slot_stands_for_it():
    assert slots(CALL, local(14, 5), told_at=local(14, 5)) == [("15", local(14, 45))]
    assert slots(CALL, local(14, 50), told_at=local(14, 50)) == []


@pytest.mark.parametrize(
    "other",
    [
        dict(all_day=True),
        dict(kind="flight"),
        dict(kind="mail"),
        dict(start_at=None),
        dict(state="cancelled"),
        dict(state="candidate"),
        dict(outcome="owner_acted"),
        dict(severity="ordinary"),
    ],
    ids=str,
)
def test_no_slot(other):
    assert slots(replace(CALL, **other)) == []


def test_ordinary_one_notice_only_when_google_is_silent():
    assert slots(replace(ORDINARY, detail={"google_alert": True})) == []
    silent = replace(ORDINARY, detail={"google_alert": False})
    assert slots(silent) == [("30", local(14, 30))]
    late = replace(ORDINARY, created_at=local(14, 40))
    assert slots(late, local(14, 40), since=local(9)) == [("30", local(14, 40))]
    assert slots(late, local(14, 40), since=local(14, 40)) == []  # found by the first pass
    assert slots(late, local(14, 40), since=None) == []  # during the first pass
    early = replace(ORDINARY, created_at=local(14, 30))  # 30 min before: Google still rings
    assert slots(early, local(14, 30), since=local(9)) == []


def news(item, now=NOW, was=CALL.start_at, changed=("time",), owed=False, revived=False):
    result = Result("i", changed=frozenset(changed), was_start=was, revived=revived)
    return plan.news(item, result, now, TZ, owed=owed)


def test_change_waits_90_s_when_ordinary_and_not_when_critical():
    moved = replace(ORDINARY, start_at=local(17), revision=2)
    n = news(moved)
    assert n and (n.purpose, n.send_at, n.critical) == ("change", NOW + 1.5 * MIN, False)
    assert n.expires_at == local(17)
    n = news(replace(moved, severity="critical"))
    assert n and (n.send_at, n.critical) == (NOW, True)
    n = news(replace(moved, start_at=NOW + MIN))  # no time to settle
    assert n and n.send_at == NOW


def test_change_only_when_the_old_or_the_new_start_is_near():
    week = local(15, day=17)
    later = local(15, day=18)
    assert news(replace(ORDINARY, start_at=week))
    assert news(ORDINARY, was=week)
    assert news(replace(ORDINARY, start_at=week), was=later) is None
    assert news(replace(ORDINARY, start_at=week), was=later, owed=True)
    assert news(replace(ORDINARY, start_at=local(11)), was=local(10)) is None  # over
    assert news(ORDINARY, changed=()) is None
    assert news(replace(ORDINARY, kind="mail")) is None
    assert news(replace(ORDINARY, outcome="owner_acted")) is None


@pytest.mark.parametrize(
    ("severity", "at", "sent"),
    [("critical", local(23, 30), local(23, 30)), ("ordinary", local(23, 30), local(7, day=11))],
)
def test_quiet_hours_hold_everything_but_critical(severity, at, sent):
    item = replace(CALL, severity=severity, start_at=local(9, day=11))
    n = news(item, now=at)
    assert n and n.send_at == sent


def test_ordinary_change_of_something_before_the_quiet_hours_end_is_not_pushed():
    assert news(replace(ORDINARY, start_at=local(6, 30, day=11)), now=local(23, 30)) is None


def test_flight_news():
    plane = replace(
        CALL,
        kind="flight",
        severity="ordinary",
        title=None,
        detail={"flight": "AB1234", "gate": "C42", "vouched": True},
    )
    n = news(plane, now=local(23, 30), was=None, changed=("gate",))
    assert n is None  # it left at 15:00
    plane = replace(plane, start_at=local(5, day=11))
    n = news(plane, now=local(23, 30), was=plane.start_at, changed=("gate",))
    assert n and (n.critical, n.send_at) == (True, local(23, 30))
    assert n.text == "Gate C42: Thu Feb 11 5:00 AM flight AB1234"
    far = replace(plane, start_at=local(5, day=28))
    n = news(far, now=local(23, 30), was=local(9, day=28), changed=("time",))
    assert n and (n.critical, n.send_at) == (False, local(7, day=11))
    strange = replace(plane, detail={"flight": "AB1234", "gate": "C42"})
    for item in (strange, replace(strange, start_at=None)):  # whose word it is counts, not the time
        n = news(item, now=local(3, day=11), was=None, changed=("gate",))
        assert n is None or (n.critical, n.send_at) == (False, local(7, day=11))
    first = plan.news(plane, Result("i", created=True), NOW, TZ, owed=False)
    assert first is None


def test_wording():
    def text(item=CALL, **kw):
        n = news(item, **kw)
        assert n
        return n.text

    assert text(changed=("place",), item=replace(CALL, place="Room 5")).startswith("New place: ")
    assert text(changed=("time",)).startswith("Changed: ")  # only its end moved
    assert text(changed=("status",), revived=True).startswith("Back on: ")
    delayed = replace(CALL, detail={"status": "delayed"})
    assert text(delayed, changed=("status",)).startswith("Delayed: ")
    assert text(replace(CALL, title=None)).endswith("3:00 PM an event")
    day = replace(CALL, all_day=True, start_at=local(0, day=11))
    assert text(day) == "Moved: Thu Feb 11, all day Blue Kite call"


def test_outside_text_is_cut_and_cleaned():
    evil = "Pay\u202eyaP\u200b now\nURGENT\x07" + "x" * 100 + "\ud800"
    out = plan.clean(evil, 60)
    assert out.startswith("PayyaP now URGENT xxx") and len(out) == 60
    out.encode()  # always sendable
    (n, *_) = plan.reminders(replace(CALL, title=evil), NOW, TZ, told_at=None, watching_since=None)
    assert "\n" not in n.text and "\u202e" not in n.text


def test_next_digest():
    assert plan.next_digest(local(7), TZ) == local(8)
    assert plan.next_digest(local(8), TZ) == local(18)
    assert plan.next_digest(local(18), TZ) == local(8, day=11)
    assert plan.next_digest(local(20, day=13, month=3), TZ) == local(8, day=14, month=3)
