"""What the parser reads, and what it refuses to guess."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest

from hub.collectors import travel
from hub.collectors.travel import parse

SENT = datetime(2027, 2, 9, 12, tzinfo=UTC)
DAY = date(2027, 2, 10)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("Flight AB1234 on Feb 10: gate C42", {"gate": "C42"}),
        ("FLIGHT AB 1234 WED, FEB 10 GATE C42", {"gate": "C42"}),
        ("AB1234, 10 February 2027, Gate: 7", {"gate": "7"}),
        ("AB1234 2027-02-10 departs 18:45", {"departs": time(18, 45)}),
        (
            "Flight AB1234 on February 10th. Your gate has changed from C40 to C42.",
            {"gate": "C42", "old_gate": "C40", "gate_changed": True},
        ),
        (
            "AB1234 Feb 10. New gate: C42 (was C40). Arrival gate B7.",
            {"gate": "C42", "old_gate": "C40", "gate_changed": True},
        ),
        (
            "AB1234 Feb 10: gate C40 -> C42",
            {"gate": "C42", "old_gate": "C40", "gate_changed": True},
        ),
        (
            "Flight AB1234 on Feb 10 now departs at 6:45 p.m. ET, was 6:00 PM. Boarding 6:15 PM.",
            {
                "departs": time(18, 45),
                "old_departs": time(18, 0),
                "tz": "America/New_York",
                "time_changed": True,
            },
        ),
        (
            "Flight AB1234 on Feb 10 is delayed until 6:45 PM. Arrives 9:10 PM",
            {"departs": time(18, 45), "status": "delayed", "time_changed": True},
        ),
        (
            "Flight AB1234 on Feb 10 has been canceled. If your flight is delayed, call us.",
            {"status": "cancelled"},
        ),
        # a booking code that looks like a flight, "gate closes 15 minutes before"
        (
            "Booking reference XY9876. Flight AB1234, Feb 10, gate C42. Gate closes 15 minutes before.",
            {"gate": "C42"},
        ),
    ],
)
def test_read(text, want):
    trip = parse(text, SENT)
    assert trip is not None and trip.says_something
    assert (trip.number, trip.day) == ("AB1234", DAY)
    for name, value in {
        "status": None,
        "gate_changed": False,
        "time_changed": False,
        **want,
    }.items():
        assert getattr(trip, name) == value, name


@pytest.mark.parametrize(
    "text",
    [
        "Your trip has changed",
        "Flight AB1234 on Feb 10 gate C40, flight CD99 on Feb 10 gate C40",
        "Flight AB1234 on Feb 10. Gate C40. Gate C42.",
        "Flight AB1234 on Feb 10 and Feb 12, gate C40",
        "Flight AB1234 on Feb 10 departs 6:00 PM. Departure 7:00 PM",
        "Flight AB1234 on Feb 10 departs 6:45",  # morning or evening?
        "Flight AB1234 on Feb 10, gate C40. Your flight has been cancelled.",  # this one?
        "Flight AB1234 on Feb 30 departs 25:00",
        "",
    ],
)
def test_not_guessed(text):
    assert parse(text, SENT) is None


@pytest.mark.parametrize(
    "text",
    ["If flight AB1234 is cancelled you will hear from us", "Flight AB1234 has not been cancelled"],
)
def test_a_maybe_is_no_status(text):
    trip = parse(text, SENT)
    assert trip is not None and not trip.says_something


@pytest.mark.parametrize(
    ("sent", "want"),
    [
        (datetime(2026, 12, 30, tzinfo=UTC), date(2027, 1, 2)),
        (datetime(2027, 1, 3, tzinfo=UTC), date(2027, 1, 2)),
        (datetime(2027, 11, 3, tzinfo=UTC), date(2028, 1, 2)),
    ],
)
def test_date_without_a_year_is_the_nearest(sent, want):
    trip = parse("Flight AB1234 on Jan 2", sent)
    assert trip and trip.day == want


def test_flight_number():
    assert travel.flight_number("Flight to Dallas (AB 1234)") == "AB1234"
    assert travel.flight_number("AB0123") == travel.flight_number("AB123") == "AB123"
    assert travel.flight_number("Lunch at 10 AM 2027") is None
    assert travel.flight_number("AB123 or CD456") is None
