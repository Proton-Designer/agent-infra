"""The cases of the review, from a made-up mailbox and calendar through the real store and sender to the phone."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from hub import clockguard
from hub.collectors.google import GoogleError
from hub.collectors.loop import loop
from hub.items import store
from tests.collectors.conftest import (
    AIRLINE,
    FRIEND,
    STRANGER,
    TZ,
    auth,
    event,
    local,
    mail,
    make_world,
    move,
)

MIN = timedelta(minutes=1)
GONE = GoogleError("gone", "http_404")
DOWN = GoogleError("transient", "http_500")


def ics(uid: str, start: str = "20270210T150000", extra: str = "") -> str:
    return (
        "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n"
        f"DTSTART;TZID={TZ}:{start}\r\nUID:{uid[:9]}\r\n {uid[9:]}\r\n{extra}SUMMARY:x\r\nEND:VEVENT\r\nEND:VCALENDAR"
    )


# ---- mail
async def test_gate_c40_to_c42_and_an_agents_report_one_item_one_notice(world):
    await world.set("collect_named_people", ["harborair.example"])
    world.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40, departs 6:00 PM"))
    await world.run(local(11))
    assert world.told() == []
    world.google.deliver(mail("Gate change: flight AB1234 on Feb 10 now leaves from gate C42"))
    await world.run(local(11, 2))
    async with world.db.write() as c:  # what an agent saw in another mailbox
        report = store.Seen(
            kind="report",
            aliases=(store.flight_alias("AB1234", "2027-02-10"),),
            seen_at=world.now,
            detail={"gate": "C42"},
        )
        await world.collectors.sender.plan(c, await store.upsert(c, report, world.now), world.now)
    await world.run(local(11, 5))
    assert world.told() == ["Gate C42: Wed Feb 10 6:00 PM flight"]
    (item,) = await world.items()
    assert item["severity"] == "critical"


async def test_first_mail_about_a_flight_that_says_changed_is_told(world):
    """The board had no gate: the mail's own word "changed" counts."""
    world.google.deliver(mail("Gate change: flight AB1234 on Feb 10 now leaves from gate C42"))
    await world.run(local(10, 3))
    assert world.told() == ["Gate C42: flight"]


async def test_flight_cancelled_that_the_board_did_not_know_is_told(world):
    world.google.deliver(mail("Flight AB1234 on Feb 10 has been cancelled"))
    await world.run(local(10, 3))
    assert world.told() == ["Cancelled: flight"]


async def test_gate_mail_and_calendar_event_from_gmail_are_one_item(world):
    await world.set("collect_named_people", ["harborair.example"])
    trip = event("fl", local(18), "Flight to Dallas (AB 1234)", eventType="fromGmail")
    world.events.append(trip)
    await world.run(local(10, 5))
    world.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40"))
    await world.run(local(10, 8))
    # Google rewrites the event right after the mail, and the hub sees that first: the new gate is still news
    world.google.deliver(mail("Gate change: flight AB1234 on Feb 10, new gate C42"))
    trip["updated"] = store.iso(world.now + timedelta(seconds=5))
    await world.run(local(10, 12))
    assert world.told() == ["Gate C42: Wed Feb 10 6:00 PM flight"]
    assert len(await world.items()) == 1


async def test_new_departure_time_in_the_zone_of_the_airport(world):
    await world.set("collect_named_people", ["harborair.example"])
    start = {"dateTime": "2027-02-10T17:00:00-06:00", "timeZone": "America/New_York"}
    world.events.append(event("fl", local(17), "Flight AB1234") | {"start": start})  # 6 PM there
    await world.run(local(10, 3))
    world.google.deliver(mail("Flight AB1234 on Feb 10 delayed to 6:45 PM"))
    await world.run(local(10, 5))
    (item,) = await world.items()
    assert item["start_at"] == store.iso(local(17, 45))
    assert world.told() == ["Delayed: Wed Feb 10 5:45 PM flight"]


async def test_the_calendars_newer_time_stays_when_an_older_mail_comes_late(world):
    await world.set("collect_named_people", ["harborair.example"])
    trip = event("fl", local(18), "Flight AB1234")
    world.events.append(trip)
    await world.run(local(10, 3))
    move(trip, local(20), local(10, 3))
    await world.run(local(10, 6))
    world.google.deliver(mail("Flight AB1234 on Feb 10 delayed to 6:45 PM"), local(10, 2))
    await world.run(local(10, 8))
    (item,) = await world.items()
    assert item["start_at"] == store.iso(local(20))
    assert world.told() == [
        "Moved: Wed Feb 10 8:00 PM flight",
        "Delayed: Wed Feb 10 8:00 PM flight",
    ]


async def test_another_sender_does_not_move_a_known_flight(world):
    world.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40"))
    await world.run(local(10, 3))
    world.google.deliver(
        mail("Flight AB1234 on Feb 10 has been cancelled", "Deals <x@elsewhere.example>")
    )
    await world.run(local(10, 5))
    assert world.told() == ["Travel mail, tap to read"]
    assert [i["state"] for i in await world.items()] == ["open", "open"]


async def test_ten_newsletters_nothing(world):
    for i in range(10):
        world.google.deliver(
            mail(f"Our news {i}", STRANGER, List_Unsubscribe="<mailto:x@newcomer.example>")
        )
    await world.run(local(19))
    assert (await world.items(), world.told(), await world.counted()) == ([], [], 0)


async def test_password_mail_nothing_even_from_the_critical_list(world):
    await world.set("collect_critical_senders", ["bluekite.example"])
    world.google.deliver(mail("Reset your password", FRIEND))
    world.google.deliver(mail("123456 is your code", STRANGER))
    await world.run(local(19))
    assert (await world.items(), world.told(), await world.counted()) == ([], [], 0)


async def test_the_hubs_own_mail_nothing(world):
    world.google.deliver(mail("[HUB] ring robin 10:00:00 #1", STRANGER))
    world.google.deliver(mail("Anything", "Hub <hub@example.test>"))
    await world.run(local(19))
    assert (await world.items(), world.told(), await world.counted()) == ([], [], 0)


@pytest.mark.parametrize("mail_first", [True, False])
async def test_invitation_event_and_recording_of_one_call_one_item(world, mail_first):
    await world.set("collect_named_people", ["robin@bluekite.example"])
    e = event("call", local(15), "Harbor Cafe plan")
    invitation = mail(
        "Invitation: Harbor Cafe plan @ Wed Feb 10", FRIEND, ics=ics("call@calendar.example")
    )
    for first in (mail_first, not mail_first):
        if first:
            world.google.deliver(invitation)
        else:
            world.events.append(e)
        await world.run(world.now + 3 * MIN)
    (item,) = await world.items()
    assert (item["kind"], item["title"]) == ("calendar", "Harbor Cafe plan")
    await world.run(local(16))
    world.google.deliver(mail("Recording of Harbor Cafe plan is ready", "R <rec@meetings.example>"))
    await world.run(local(16, 5))
    assert len(await world.items()) == 1
    assert world.told() == []


async def test_an_old_invitation_does_not_move_the_call_back(world):
    await world.set("collect_named_people", ["bluekite.example"])
    e = event(
        "call", local(17), updated=store.iso(local(9))
    )  # moved from 15:00 before the hub knew it
    world.events.append(e)
    await world.run(local(10, 3))
    world.google.deliver(mail("Accepted: Blue Kite call", FRIEND, ics=ics("call@calendar.example")))
    await world.run(local(10, 6))
    (item,) = await world.items()
    assert (item["start_at"], item["title"]) == (store.iso(local(17)), "Blue Kite call")
    # and a real change made a moment before that mail still counts
    move(e, local(18), local(10, 2))
    await world.run(local(10, 9))
    assert world.told() == ["Moved: Wed Feb 10 6:00 PM event"]


async def test_recording_by_the_room_in_a_weekly_call(world):
    """Every date of a series has the same room: the recording belongs to the one just over."""
    for day in (10, 17):
        world.events.append(
            event(
                f"w_{day}",
                local(12, day=day),
                iCalUID="w@calendar.example",
                recurringEventId="w",
                hangoutLink="https://meet.google.com/abc-defg-hij",
            )
        )
    await world.look_far()
    await world.run(local(12, 40))
    world.google.deliver(mail("Transcript (abc-defg-hij)", "R <rec@meetings.example>"))
    await world.run(local(12, 45))
    items = await world.items()
    assert len(items) == 2
    aliases = await world.db.fetchall("SELECT item_id FROM item_aliases WHERE source='gmail'")
    assert [a["item_id"] for a in aliases] == [
        i["id"] for i in items if i["start_at"] == store.iso(local(12))
    ]


async def test_switch_on_with_200_old_mails_none(db):
    w = make_world(db, local(10))
    for i in range(200):
        w.google.deliver(mail(f"Hello {i}", STRANGER), local(9))
        w.google.deliver(mail("Your trip has changed"), local(9))
    await w.run(local(10, 5))
    assert (await w.items(), w.told(), await w.counted()) == ([], [], 0)
    assert "message" not in w.google.calls  # not one was looked at


async def test_switched_off_and_on_again_looks_at_nothing_of_the_time_between(world):
    await world.set("collect_gmail_mode", "off")
    await world.run(local(11))
    world.google.deliver(mail("Your trip has changed"))
    await world.run(local(11, 5))
    await world.set("collect_gmail_mode", "on")
    await world.run(local(11, 10))
    assert await world.items() == []


async def test_mail_from_people_he_does_not_know_is_a_count_in_the_digest(world):
    for hour in (10, 12, 17):
        await world.run(local(hour, 30))
        world.google.deliver(mail("Important: a question", STRANGER))
    await world.run(local(17, 59))
    assert world.told() == [] and await world.items() == []
    await world.run(local(18, 10))
    assert world.told() == ["Digest: 1 hub notice, on the hub"]
    lines = "SELECT text FROM item_outbox WHERE class='digest' AND state='sent' ORDER BY send_at"
    assert [r["text"] for r in await world.db.fetchall(lines)] == [
        "3 new mails from people not on your lists"
    ]
    world.google.deliver(mail("And another", STRANGER))
    await world.run(local(8, 10, day=11))
    assert world.told()[1:] == ["Digest: 1 hub notice, on the hub"]
    assert [r["text"] for r in await world.db.fetchall(lines)][1:] == [
        "1 new mail from people not on your lists"
    ]


async def test_critical_sender_and_named_person_are_items(world):
    await world.set("collect_critical_senders", ["bluekite.example"])
    await world.set("collect_named_people", ["sam@newcomer.example"])
    world.google.deliver(mail("About tomorrow", FRIEND))
    world.google.deliver(mail("Hello", STRANGER))
    await world.run(local(10, 3))
    assert [(i["title"], i["kind"], i["severity"], i["outside"]) for i in await world.items()] == [
        ("About tomorrow", "mail", "critical", 1),
        ("Hello", "mail", "ordinary", 1),
    ]


@pytest.mark.parametrize(
    "forged",
    [
        {"sender": '"robin@bluekite.example" <sam@newcomer.example>'},
        {"sender": FRIEND, "auth_results": auth("bluekite.example", "fail", "fail")},
        {"sender": FRIEND, "auth_results": auth("newcomer.example")},
        {"sender": FRIEND, "auth_results": None},
        {"sender": FRIEND, "auth_results": "other.example; dkim=pass header.i=@bluekite.example"},
        {
            "sender": FRIEND,
            "auth_results": 'mx.google.com; spf=pass smtp.mailfrom="a; dkim=pass header.i=@bluekite.example x"@newcomer.example',
        },
        {"sender": "x@notbluekite.example"},
    ],
    ids=["name", "failed", "other-domain", "none", "not-gmail", "quoted", "part-of-a-domain"],
)
async def test_a_forged_sender_is_a_stranger(world, forged):
    await world.set("collect_critical_senders", ["robin@bluekite.example", "bluekite.example"])
    world.google.deliver(mail("Call me", **forged))
    await world.run(local(10, 3))
    assert await world.items() == []
    assert await world.counted() == 1


async def test_he_forwards_a_mail_to_himself(world):
    me = "Me <me@example.test>"
    world.google.deliver(
        mail("Fwd: Rental papers", me, labels=("SENT", "INBOX"), auth_results=None)
    )
    world.google.deliver(mail("Fwd: For Robin", me, labels=("SENT",), to="robin@bluekite.example"))
    world.google.deliver(mail("Fwd: Not from him", STRANGER))
    await world.run(local(10, 3))
    assert [(i["title"], i["kind"]) for i in await world.items()] == [
        ("Fwd: Rental papers", "forwarded")
    ]
    assert await world.counted() == 1


@pytest.mark.parametrize("label", ["DRAFT", "SENT", "SPAM", "TRASH"])
async def test_sent_draft_spam_and_trash_are_ignored(world, label):
    world.google.deliver(mail("Your trip has changed", labels=(label,)))
    await world.run(local(10, 3))
    assert (await world.items(), world.told()) == ([], [])


@pytest.mark.parametrize(
    "body",
    [
        "See the app for details.",
        "Flight AB1234 on Feb 10, gate C40. Flight AB99 on Feb 10, gate B2.",
        "Flight AB1234 on Feb 10. Gate C40. Please go to gate C42.",
    ],
)
async def test_travel_mail_the_hub_cannot_read_is_told(world, body):
    no_reply: dict[str, Any] = {
        "List_Unsubscribe": "<https://harborair.example/u>",
        "Auto_Submitted": "auto-generated",
    }
    world.google.deliver(
        mail(
            "Your trip has changed",
            "Harbor Air <no-reply@harborair.example>",
            body=body,
            **no_reply,
        )
    )
    await world.run(local(10, 3))
    assert world.told() == ["Travel mail, tap to read"]
    (item,) = await world.items()
    assert item["title"] == "Your trip has changed"


async def test_travel_mail_is_opened_only_when_he_allows_it(world):
    await world.set("open_matched_mail", "off")
    body = "Flight AB1234 on Feb 10 now leaves from gate C42."
    world.google.deliver(mail("Your trip has changed", body=body))
    await world.run(local(10, 3))
    assert world.google.opened == []
    assert world.told() == ["Travel mail, tap to read"]
    await world.set("open_matched_mail", "on")
    html = (
        "<table><tr><td>Flight AB1234</td><td>Feb 10</td><td>New gate</td><td>C42</td></tr></table>"
    )
    world.google.deliver(mail("Your trip has changed", html=html))
    await world.run(local(10, 5))
    assert world.told()[1:] == ["Gate C42: flight"]


async def test_offers_are_not_travel(world):
    world.google.deliver(
        mail("Your trip to the sea: 40% off", labels=("INBOX", "CATEGORY_PROMOTIONS"))
    )
    world.google.deliver(mail("Hotel booking deals", List_Id="<deals>"))
    await world.run(local(10, 3))
    assert (await world.items(), world.told()) == ([], [])


# ---- a lost cursor
async def test_history_expired_nothing_missed_nothing_doubled(world):
    world.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40, departs 6:00 PM"))
    world.google.deliver(mail("Hello", STRANGER))
    await world.run(local(10, 5))
    for i in range(7):
        world.google.deliver(mail(f"Hello {i}", STRANGER), local(10, 6 + i))
    world.google.deliver(
        mail("Gate change: flight AB1234 on Feb 10 now leaves from gate C42"), local(10, 20)
    )
    world.google.oldest_history = world.google.history_id + 1
    world.now = local(12)
    await world.run(local(12, 5))
    assert world.told() == ["Gate C42: Wed Feb 10 6:00 PM flight"]
    assert len(await world.items()) == 1
    assert await world.counted() == 8


async def test_a_mail_that_cannot_be_fetched_now_is_fetched_later(world):
    world.google.deliver(mail("Your trip has changed"))
    world.google.fail["message"] = DOWN
    await world.run(local(10, 5))
    assert await world.items() == []
    world.google.fail.clear()
    await world.run(local(10, 7))
    assert len(world.told()) == 1


# ---- calendar
async def test_private_event_is_seen(world):
    world.events.append(event("p", local(15), "Dentist", visibility="private"))
    busy_only = event("b", local(16))
    del busy_only["summary"]
    world.events.append(busy_only)
    await world.run(local(10, 3))
    assert [i["title"] for i in await world.items()] == ["Dentist", None]


async def test_event_from_gmail_is_seen_and_critical(world):
    world.events += [
        event("fl", local(15), "Flight to Dallas (AB 1234)", eventType="fromGmail"),
        event("t", local(20), "Table at Harbor Cafe", eventType="fromGmail"),
    ]
    await world.run(local(10, 3))
    assert [i["severity"] for i in await world.items()] == ["critical", "ordinary"]


async def test_all_day_event_starts_at_midnight_in_his_zone_and_rings_never(world):
    day: dict[str, Any] = {"start": {"date": "2027-02-11"}, "end": {"date": "2027-02-12"}}
    world.events.append(event("d", local(0, day=11), "Harbor Cafe closed") | day)
    world.google.popup = False
    await world.run(local(12, day=11), 5 * MIN)
    (item,) = await world.items()
    assert (item["start_at"], item["all_day"]) == (store.iso(local(0, day=11)), 1)
    assert world.told() == []


async def test_event_booked_long_ago_appears_when_35_days_become_30(world):
    start = local(15, day=17, month=3)
    world.events.append(event("far", start))
    await world.run(local(10, 5))
    assert await world.items() == []
    world.now = local(9, day=15)  # nothing changed since: only a new listing finds it
    await world.run(local(16, day=15), 10 * MIN)
    assert len(await world.items()) == 1


async def test_a_page_fails_nothing_is_cancelled(world):
    world.events += [event(f"e{i}", local(15) + i * MIN) for i in range(7)]
    await world.run(local(10, 3))
    world.google.fail_page = 2
    del world.events[4:]
    await world.run(local(10, 8))
    assert {i["state"] for i in await world.items()} == {"open"}
    world.google.fail_page = 0
    await world.run(local(10, 12))
    states = [i["state"] for i in await world.items()]
    assert (states.count("open"), states.count("cancelled")) == (4, 3)


async def test_cancelled_only_when_google_says_so_when_asked(world):
    world.events.append(event("e", local(15)))
    await world.run(local(10, 3))
    world.google.fail["event"] = DOWN
    e = world.events.pop()
    await world.run(local(10, 6))
    assert [i["state"] for i in await world.items()] == ["open"]
    # it was moved to another month: not gone, and told as moved
    world.google.fail.clear()
    move(e, local(15, day=20, month=4), local(10, 5))
    world.events.append(e)
    await world.run(local(10, 10))
    (item,) = await world.items()
    assert item["state"] == "open"
    assert world.told() == ["Moved: Tue Apr 20 3:00 PM event"]


async def test_two_calls_in_one_personal_room_stay_two(world):
    room: dict[str, Any] = {"location": "https://zoom.us/j/123456789"}
    first = event("a", local(15), "Robin", **room)
    world.events.append(first)
    await world.run(local(10, 3))
    move(first, local(17), local(10, 3))
    world.events.append(event("b", local(15), "Kim", **room))  # takes the time that got free
    await world.run(local(10, 6))
    assert [i["title"] for i in await world.items()] == ["Robin", "Kim"]


async def test_one_date_of_a_weekly_call_moves(world):
    days = (10, 17, 24)
    for day in days:
        planned = event("x", local(15, day=day))["start"]
        world.events.append(
            event(
                f"w_{day}",
                local(15, day=day),
                iCalUID="w@calendar.example",
                recurringEventId="w",
                originalStartTime=planned,
            )
        )
    await world.look_far()
    await world.run(local(10, 3))
    moved = event("w_10", local(17), updated=store.iso(local(10, 3)))
    world.events[0] = {**world.events[0], **{k: moved[k] for k in ("start", "end", "updated")}}
    await world.run(local(10, 7))
    items = await world.items()
    assert [i["start_at"] for i in items] == [
        store.iso(t) for t in (local(17), local(15, day=17), local(15, day=24))
    ]
    assert world.told() == ["Moved: Wed Feb 10 5:00 PM event"]


async def test_a_single_event_becomes_a_series_nothing_is_cancelled(world):
    e = event("s", local(15))
    world.events.append(e)
    await world.run(local(10, 3))
    series = [
        event(f"s_{day}", local(15, day=day), iCalUID=e["iCalUID"], recurringEventId="s")
        for day in (10, 17)
    ]
    world.events[:] = series
    world.google.calendars["primary"].append(
        {**e, "recurrence": ["RRULE:FREQ=WEEKLY"], "status": "cancelled"}
    )
    await world.look_far()
    await world.run(local(10, 6))
    assert [i["state"] for i in await world.items()] == ["open", "open"]
    assert world.told() == []


def guests(answer: str, *others: str) -> dict[str, Any]:
    return {
        "attendees": [
            {"email": "me@example.test", "self": True, "responseStatus": answer},
            *({"email": o, "responseStatus": "accepted"} for o in others),
        ]
    }


async def test_declined_is_no_item_and_declining_later_is_quiet(world):
    world.google.popup = False
    world.events += [
        event("never", local(15), **guests("declined")),
        event("later", local(16), **guests("accepted")),
    ]
    await world.run(local(10, 3))
    assert len(await world.items()) == 1
    world.events[1] |= guests("declined") | {"updated": store.iso(local(10, 3))}
    await world.run(local(10, 6))
    (item,) = await world.items()
    assert (item["state"], item["outcome"]) == ("closed", "owner_acted")
    world.events[1] |= guests("accepted") | {"updated": store.iso(local(10, 6))}
    await world.run(local(16))
    (item,) = await world.items()
    assert item["state"] == "open"
    assert world.told() == ["4:00 PM event"]  # only its one reminder
    assert world.push.phone[-1][0] == local(15, 30)


async def test_declined_on_one_calendar_and_kept_on_the_other(db):
    w = make_world(db, local(10), calendars=("primary", "work@example.test"))
    both = [event("a", local(15), iCalUID="u"), event("b", local(15), iCalUID="u")]
    w.google.calendars = {"primary": both[:1], "work@example.test": both[1:]}
    await w.run(local(10, 3))
    both[0].update(guests("declined"))
    w.google.calendars["primary"][0].update(guests("declined"))
    await w.run(local(10, 6))
    assert [i["state"] for i in await w.items()] == ["open"]
    w.google.calendars["work@example.test"][0].update(guests("declined"))
    await w.run(local(10, 10))
    assert [i["state"] for i in await w.items()] == ["closed"]
    assert w.told() == []
    assert "work@example.test" not in await w.dump()


async def test_what_makes_a_calendar_event_critical(world):
    await world.set("collect_critical_senders", ["robin@bluekite.example"])
    await world.set("collect_critical_words", ["exam", "board meeting"])
    other = {"organizer": {"email": "sam@newcomer.example"}}
    cases: dict[str, dict[str, Any]] = {
        "Coffee": guests("accepted", "robin@bluekite.example"),
        "Final EXAM, room 4": {},
        "Example of a talk": {},
        "Call with Robin": {"organizer": {"email": "Robin@bluekite.example"}},
        "Flight AB1234": other,  # anybody can write that into an invitation
        "Train to Austin": {},
    }
    for i, (title, more) in enumerate(cases.items()):
        world.events.append(event(f"e{i}", local(12) + i * MIN, title, **more))
    await world.run(local(10, 3))
    assert {i["title"] for i in await world.items() if i["severity"] == "critical"} == {
        "Coffee",
        "Final EXAM, room 4",
        "Call with Robin",
        "Train to Austin",
    }


async def test_calendar_that_does_not_remind_gets_the_hubs_notice(world):
    world.google.popup = False
    mine: dict[str, Any] = {
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 5}]}
    }
    world.events += [event("e", local(12)), event("f", local(13), **mine)]
    world.events.append(event("focus", local(14), "Focus", eventType="focusTime"))
    await world.run(local(15))
    assert world.told() == ["12:00 PM event"]


async def test_a_link_in_the_place_stays_out_of_the_push(world):
    world.collectors.sender.cfg = replace(world.collectors.sender.cfg, titles=True)
    world.google.popup = False
    world.events.append(
        event("e", local(12), location="Room 4, https://zoom.us/j/123456789?pwd=secret")
    )
    await world.run(local(12))
    assert world.told() == ["12:00 PM Blue Kite call (Room 4,)"]
    assert [i["place"] for i in await world.items()] == ["Room 4,"]
    assert "secret" not in await world.dump()


# ---- sign-in and failures
async def test_mail_sign_in_dies_one_alarm_and_google_is_left_alone(world):
    world.google.dead.add("g1")
    await world.run(local(12))
    assert len(world.told()) == 1
    assert world.told()[0].startswith("No news from mail") and "sign-in" in world.told()[0]
    calls = world.google.calls.count("history")
    assert calls == 1  # the one that was refused
    world.google.deliver(mail("Your trip has changed"))
    world.google.token["gmail"] = "g2"  # he signed in again
    await world.run(local(12, 3))
    assert world.told()[1:] == ["Travel mail, tap to read"]
    # the calendar went on all the time
    row = await world.db.fetchone("SELECT alarm, alarm_at FROM collectors WHERE name='calendar'")
    assert row["alarm"] == 0


async def test_a_failing_calendar_does_not_stop_the_mail(world):
    world.google.fail["events"] = DOWN
    world.google.deliver(mail("Your trip has changed"))
    await world.run(local(10, 3))
    assert len(await world.items()) == 1


async def test_rate_limit_is_answered_with_patience(world):
    world.google.fail["events"] = GoogleError("rate_limited", "http_429")
    world.google.calls.clear()
    await world.run(local(10, 21))
    assert 3 <= world.google.calls.count("events") <= 6
    world.google.fail.clear()
    await world.run(local(10, 31))
    row = await world.db.fetchone("SELECT alarm FROM collectors WHERE name='calendar'")
    assert row["alarm"] == 0


async def test_the_loop_goes_on(world, monkeypatch):
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)
        world.google.deliver(mail("Your trip has changed"))
        if len(waits) == 3:
            raise asyncio.CancelledError

    times = iter(local(10, 5) + i * MIN for i in range(5))
    monkeypatch.setattr("hub.collectors.loop.asyncio.sleep", sleep)
    c = world.collectors
    with pytest.raises(asyncio.CancelledError):
        await loop(world.db, c.sender, lambda: world.google, c.cfg, clock=lambda: next(times))
    assert waits == [30, 30, 30]
    assert len(await world.items()) == 2


# ---- modes
async def test_off_by_default_google_is_never_built(db):
    w = make_world(db, local(10), mode="off")
    w.collectors._make = lambda: pytest.fail("built while everything is off")
    await w.run(local(10, 5))
    assert await db.fetchall("SELECT * FROM collectors") == []


async def test_shadow_writes_items_while_nothing_can_leave_and_rests_otherwise(db):
    w = make_world(db, local(10), mode="shadow")
    w.events.append(event("e", local(15)))
    await w.run(local(10, 5))
    assert w.google.calls == []  # the sender is on
    await w.set("items_sender_mode", "shadow")
    await w.run(local(10, 10))
    w.google.deliver(mail("Your trip has changed"))
    await w.run(local(10, 15))
    assert len(await w.items()) == 2 and w.push.phone == []
    assert [r["state"] for r in await db.fetchall("SELECT state FROM item_outbox")] == ["shadow"]


async def test_date_missing_in_the_mail_is_taken_from_the_board(world):
    await world.set("collect_named_people", ["harborair.example"])
    world.events.append(event("fl", local(18), "Flight AB1234"))
    await world.run(local(10, 3))
    world.google.deliver(mail("AB1234: new gate C42"))
    world.google.deliver(mail("AB77: new gate C42", AIRLINE))  # which day?
    await world.run(local(10, 5))
    assert sorted(world.told()) == [
        "Gate C42: Wed Feb 10 6:00 PM flight",
        "Travel mail, tap to read",
    ]


async def test_a_jumped_clock_keeps_the_finished_pointers(world, monkeypatch):
    held = True

    async def holds() -> bool:
        return held

    monkeypatch.setattr(clockguard, "holds", holds)
    world.collectors._purged = None
    await world.collectors._purge(world.now)
    assert (
        world.collectors._purged is None
    )  # left before the delete, so it is asked again at the next pass
    held = False
    await world.collectors._purge(world.now)
    assert world.collectors._purged == world.now
