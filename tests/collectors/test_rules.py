"""One mail in, one verdict out."""

from __future__ import annotations

import pytest

from hub.collectors import gmail, ids, rules
from hub.collectors.rules import Lists, judge, on_list
from tests.collectors.conftest import AIRLINE, FRIEND, STRANGER, local, mail

LISTS = Lists(critical=frozenset({"bluekite.example"}), named=frozenset({"kim@example.com"}))


def verdict(*args, **kw) -> tuple[str, bool]:
    m = gmail._message({**mail(*args, **kw), "id": "m1", "internalDate": "0"})
    got = judge(m, LISTS, "hub@example.test")
    return got.what, got.critical


@pytest.mark.parametrize(
    "subject",
    [
        "Your verification code",
        "Password changed",
        "Neue Anmeldung: sign-in from a new device",
        "123456 is your Harbor code",
        "Your login code: 1234",
        "Security alert",
        "Re: password",
        "=?utf-8?B?WW91ciBwYXNzd29yZA==?=",  # "Your password"
        "Your pass\u200bword",
    ],
)
def test_security_mail_by_subject(subject):
    assert verdict(subject, FRIEND) == ("security", False)


def test_security_mail_by_header():
    assert verdict("Hello", FRIEND, X_Account_Notification_Type="31")[0] == "security"
    assert verdict("Hello", FRIEND, Feedback_ID="31:account-notifier")[0] == "security"


@pytest.mark.parametrize(
    "marks",
    [
        {"List_Unsubscribe": "<x>"},
        {"List_Id": "<x>"},
        {"Precedence": "bulk"},
        {"Auto_Submitted": "auto-replied"},
        {"labels": ("INBOX", "CATEGORY_SOCIAL")},
        {"sender": "No Reply <no-reply@newcomer.example>"},
        {"sender": "donotreply@newcomer.example"},
    ],
)
def test_bulk(marks):
    assert verdict("Hello", **{"sender": STRANGER, **marks}) == ("bulk", False)


@pytest.mark.parametrize(
    ("subject", "sender", "want"),
    [
        ("Hello", STRANGER, ("person", False)),
        ("Hello", FRIEND, ("mail", True)),
        ("Hello", "kim@example.com", ("mail", False)),
        ("Hello", "tim@example.com", ("person", False)),
        ("Your itinerary", AIRLINE, ("travel", False)),
        ("AB1234 is delayed", AIRLINE, ("travel", False)),
        ("Hotel reservation confirmed", AIRLINE, ("travel", False)),
        ("Your trip to Austin is 40% off", AIRLINE, ("person", False)),
        ("Re: your itinerary", STRANGER, ("person", False)),
        ("My flight AB1234 is delayed", "sam@gmail.com", ("person", False)),
        ("Recording of our call", "rec@meetings.example", ("recording", False)),
        ("Two people", "a@bluekite.example, b@bluekite.example", ("bulk", False)),
    ],
)
def test_verdicts(subject, sender, want):
    assert verdict(subject, sender) == want


def test_a_list_entry_is_a_whole_address_or_a_whole_domain():
    entries = {"example.com", "robin@bluekite.example"}
    assert on_list("Any@Example.com", entries)
    assert on_list("robin@bluekite.example", entries)
    for other in (
        "sam@bluekite.example",
        "x@notexample.com",
        "x@a.example.com",
        "example.com@x.org",
    ):
        assert not on_list(other, entries)


async def test_a_broken_list_is_empty_and_said(db, caplog):
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,'','t')",
            (rules.CRITICAL_KEY, "robin@bluekite.example"),
        )
    assert await rules.load_lists(db) == Lists()
    assert rules.CRITICAL_KEY in caplog.text and "robin" not in caplog.text


@pytest.mark.parametrize(
    ("lines", "start", "single"),
    [
        ("DTSTART:20270210T210000Z", local(15), True),
        ("DTSTART;TZID=America/New_York:20270210T160000", local(15), True),
        ("DTSTART;VALUE=DATE:20270210", local(0), True),
        ("DTSTART:20270210T230000Z\nRECURRENCE-ID:20270210T210000Z", local(15), False),
        ("DTSTART:20270210T210000Z\nRRULE:FREQ=WEEKLY", local(15), False),
    ],
)
def test_the_event_an_invitation_is_about(lines, start, single):
    text = f"BEGIN:VTIMEZONE\nDTSTART:19700101T000000\nEND:VTIMEZONE\nBEGIN:VEVENT\nUID:u\n{lines}\nEND:VEVENT\n"
    assert gmail.ics_aliases(text, "America/Chicago") == ids.ical_aliases("u", start, single=single)


def test_the_room_of_a_call():
    assert ids.room_id("https://meet.google.com/abc-defg-hij?x=1") == "abc-defg-hij"
    assert ids.room_id("https://us02web.zoom.us/j/12345678901?pwd=x") == "12345678901"
    assert ids.room_id("Meeting ID: 123 4567 8901") == "12345678901"
    assert ids.room_id("no link") is None
