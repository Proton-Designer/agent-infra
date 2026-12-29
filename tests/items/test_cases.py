"""The cases of the review, by name, played through the real store, plan and sender against a simulated calendar, mailbox, push
service and phone."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hub.items import store
from tests.items.conftest import Ev, World, flight, local

MIN = timedelta(minutes=1)


async def test_ordinary_event_no_hub_notice(world):
    world.events.append(Ev("e", local(15)))
    await world.run(local(16))
    assert world.told() == []
    assert len(await world.items()) == 1


async def test_calendar_without_google_alerts_one_notice_30_min_before(world):
    world.events.append(Ev("e", local(15), alert=False))
    await world.run(local(16))
    assert world.told() == [(local(14, 30), "3:00 PM Blue Kite call")]


async def test_meeting_added_20_min_before_one_notice(world):
    await world.run(local(13))
    world.events.append(Ev("e", local(13, 20)))
    await world.run(local(14))
    assert [t for t, _ in world.told()] == [local(13)]


async def test_meeting_found_at_switch_on_is_not_newly_added(world):
    world.events.append(Ev("e", local(10, 20)))
    await world.run(local(11))
    assert world.told() == []


async def test_critical_call_two_reminders(world):
    world.events.append(Ev("e", local(15), critical=True, place="Room 4"))
    await world.run(local(16))
    text = "3:00 PM Blue Kite call (Room 4)"
    assert world.told() == [(local(14), text), (local(14, 45), text)]
    assert world.push.high  # and both ring


async def test_critical_call_booked_40_days_ahead(world):
    world.events.append(Ev("far", local(15, day=22, month=3), critical=True))
    await world.run(local(10, 2))
    world.now = local(14, day=21, month=3)  # nothing changed since: no sync token would show it
    await world.run(local(16, day=22, month=3))
    assert [t for t, _ in world.told()][-2:] == [
        local(14, day=22, month=3),
        local(14, 45, day=22, month=3),
    ]


@pytest.mark.parametrize("critical", [True, False])
async def test_call_cancelled_2_h_ahead_no_wrong_reminder(world, critical):
    world.events.append(Ev("e", local(15), critical=critical, alert=False))
    await world.run(local(13))
    world.events.clear()
    await world.run(local(16))
    assert len(world.told()) == 1
    at, text = world.told()[0]
    assert text == "Cancelled: Wed Feb 10 3:00 PM Blue Kite call"
    assert at - local(13) == (timedelta(0) if critical else timedelta(seconds=90))


@pytest.mark.parametrize("critical", [True, False])
async def test_call_moved_at_1430_from_1500_to_1700_is_told(world, critical):
    world.events.append(Ev("e", local(15), critical=critical))
    await world.run(local(14, 30))
    before = len(world.told())
    world.events[0].start = local(17)
    await world.run(local(18))
    after = world.told()[before:]
    assert after[0][1] == "Moved: Wed Feb 10 5:00 PM Blue Kite call"
    assert after[0][0] <= local(14, 32)
    # a critical one gets the reminders of its new time, and none of the old
    assert [t for t, _ in after[1:]] == ([local(16), local(16, 45)] if critical else [])


async def test_todays_call_moved_to_next_week_is_told(world):
    world.events.append(Ev("e", local(15)))
    await world.run(local(12))
    world.events[0].start = local(15, day=17)
    await world.run(local(16))
    assert [x for _, x in world.told()] == ["Moved: Wed Feb 17 3:00 PM Blue Kite call"]


async def test_two_changes_within_90_s_one_notice_with_the_last_text(world):
    world.events.append(Ev("e", local(15)))
    await world.run(local(12))
    world.events[0].start = local(15, day=17)  # far away: only the first change was near
    await world.run(local(12, 1))
    world.events[0].start = local(15, day=18)
    await world.run(local(16))
    assert [x for _, x in world.told()] == ["Moved: Thu Feb 18 3:00 PM Blue Kite call"]


async def test_two_rsvps_and_a_typo_after_the_reminder_nothing_more(world):
    e = Ev("e", local(15), critical=True)
    world.events.append(e)
    await world.run(local(14, 5))
    e.rsvps, e.updated = 1, world.now
    await world.run(local(14, 20))
    e.rsvps, e.updated = 2, world.now
    await world.run(local(14, 50))
    e.title, e.updated = "Blue Kite call, fixed", world.now
    await world.run(local(16))
    assert [t for t, _ in world.told()] == [local(14), local(14, 45)]
    (item,) = await world.items()
    assert (item["revision"], item["title"]) == (1, "Blue Kite call, fixed")


async def test_same_event_on_two_calendars_one_item(world):
    world.events += [
        Ev("e1", local(15), uid="u", critical=True),
        Ev("e2", local(15), uid="u", cal="other@example.test", critical=True),
    ]
    await world.run(local(16))
    assert len(await world.items()) == 1
    assert len(world.told()) == 2


async def test_removed_from_one_of_two_calendars_is_not_cancelled(world):
    world.events += [
        Ev("e1", local(15), uid="u", critical=True),
        Ev("e2", local(15), uid="u", cal="other@example.test", critical=True),
    ]
    await world.run(local(12))
    del world.events[1]
    # the other calendar has no event left, so the world no longer lists it: list it once more, empty
    async with world.db.write() as c:
        listing = store.FullListing(
            calendar_id="other@example.test",
            since=local(9),
            until=local(9, day=20),
            event_ids=frozenset(),
            complete=True,
        )
        assert await store.suspects(c, listing) == ["e2"]
        assert await store.cancel_missing(c, listing, ["e2"], world.now) == []
    await world.run(local(16))
    assert [t for t, _ in world.told()] == [local(14), local(14, 45)]


async def test_all_day_event_no_2300_ping(world):
    world.events.append(Ev("day", local(0, day=11), critical=True, all_day=True, alert=False))
    await world.run(local(12, day=11))
    assert world.told() == []


async def test_two_gate_changes_in_20_min_each_told_once(world):
    start = local(18)
    world.mail += [
        (local(10, 10), flight(local(10, 10), "C40", start=start)),
        (local(11), flight(local(11), "C42")),
        (local(11, 20), flight(local(11, 20), "B7")),
        # the same mail again, and an old one that arrives late
        (local(11, 25), flight(local(11, 20), "B7")),
        (local(11, 26), flight(local(11), "C42")),
    ]
    await world.run(local(19))
    assert world.told() == [
        (local(11), "Gate C42: Wed Feb 10 6:00 PM flight AB1234"),
        (local(11, 20), "Gate B7: Wed Feb 10 6:00 PM flight AB1234"),
    ]
    assert len(await world.items()) == 1


async def test_unanswered_gate_change_one_repeat_then_the_digest(world):
    world.answers = False
    world.mail += [
        (local(10, 10), flight(local(10, 10), "C40")),
        (local(11), flight(local(11), "C42")),
    ]
    await world.run(local(20))
    text = "Gate C42: flight AB1234"
    assert world.told() == [
        (local(11), text),
        (local(11, 10), text),
        (local(18), await world.digest(text)),
    ]


async def test_travel_mail_the_hub_cannot_read_still_heard(world):
    seen = store.Seen(
        kind="flight",
        aliases=(("gmail", "g1"),),
        seen_at=local(11),
        title="Change to your trip",
        detail={"unparsed": True},
        outside=True,
    )
    world.mail.append((local(11), seen))
    await world.run(local(12))
    assert world.told() == [(local(11), "Travel mail, tap to read")]


# ---- crashes
@pytest.mark.parametrize("ahead", [True, False], ids=["scheduled", "immediate"])
@pytest.mark.parametrize("crash", ["before", "after"])
async def test_crash_right_before_or_after_a_push_2_pushes_for_2_slots(world, crash, ahead):
    """`before`: not lost. `after` (pushed, and died before it was written down): not sent twice."""
    if ahead:
        world.push.crash = crash
        world.events.append(Ev("e", local(15), critical=True))
    else:  # first seen inside the first slot: that push goes at once
        await world.run(local(14, 30))
        world.push.crash = crash
        world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(16))
    assert world.push.crash is None  # it happened
    first = local(14) if ahead else local(14, 30)
    times = [t for t, _ in world.told()]
    assert len(times) == 2 and times[1] == local(14, 45)
    assert first <= times[0] <= first + MIN
    assert len(set(world.push.sends)) == len(world.push.sends)  # no id was sent twice
    assert {r["state"] for r in await world.rows()} == {"sent"}


@pytest.mark.parametrize("off_min", [10, 90])
async def test_crash_after_a_push_and_a_long_outage_is_not_sent_again(world, off_min):
    await world.run(local(12))
    world.push.crash = "after"
    world.events.append(Ev("e", local(15), critical=True))
    await world.step()
    world.mini = False
    world.now += timedelta(seconds=30)
    await world.run(local(13, 55) + off_min * MIN)
    world.mini = True
    await world.run(local(16))
    # after 90 min only the first slot had been handed over: the second fell into the outage, and is over
    slots = [local(14), local(14, 45)] if off_min == 10 else [local(14)]
    assert [t for t, _ in world.told()] == slots


async def test_lost_answer_is_looked_up_not_sent_again(world):
    await world.run(local(12))
    world.mail.append((local(12), flight(local(12), "C40", start=local(18))))
    await world.run(local(12, 30))
    world.push.answer_lost = True
    world.mail.append((local(12, 30), flight(local(12, 30), "C42")))
    await world.run(local(12, 35))
    assert len(world.told()) == 1
    (row,) = await world.rows()
    assert row["state"] == "sent"


async def test_push_service_down_for_an_hour_nothing_lost(world):
    world.mail.append((local(10, 10), flight(local(10, 10), "C40", start=local(18))))
    await world.run(local(11))
    world.push.down = True
    world.mail.append((local(11), flight(local(11), "C42")))
    await world.run(local(12))
    assert world.told() == []
    world.push.down = False
    await world.run(local(12, 35))
    assert [x for _, x in world.told()][0] == "Gate C42: Wed Feb 10 6:00 PM flight AB1234"


# ---- the Mini is off
async def test_mini_off_30_min_over_a_critical_reminder_one_on_time(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(13, 50))
    world.mini = False
    await world.run(local(14, 20))
    world.mini = True
    await world.run(local(14, 40))
    assert [t for t, _ in world.told()] == [local(14)]
    await world.run(local(16))
    assert [t for t, _ in world.told()] == [local(14), local(14, 45)]


async def test_mini_off_for_hours_is_told(world):
    await world.run(local(11))
    world.mini = False
    await world.run(local(16))
    assert len(world.quiet()) == 1
    assert local(11, 25) <= world.quiet()[0] <= local(11, 45)
    world.mini = True
    await world.run(local(17))
    assert world.told() == []  # back: no alarm about the hours it was off
    world.mini = False
    await world.run(local(18))
    assert len(world.quiet()) == 2  # and it is armed again


async def test_quiet_push_never_arrives_while_all_is_well(world):
    await world.run(local(10, day=11))
    assert world.quiet() == []


async def test_mail_sign_in_dies_is_told(world):
    await world.run(local(11))
    world.mail_ok = False
    await world.run(local(14))
    assert len(world.told()) == 1  # one alarm, however long it lasts
    at, text = world.told()[0]
    assert text.startswith("No news from mail") and at <= local(11, 12)
    assert len(world.quiet()) == 1  # the hub vouches for nothing while one source is dead
    world.mail_ok = True
    await world.run(local(16))
    assert len(world.told()) == 1  # working again: no push
    world.mail_ok = False
    await world.run(local(17))
    assert len(world.told()) == 2  # the next outage is a new one


async def test_collector_that_fails_and_recovers_at_night_is_not_told(world):
    await world.run(local(1, day=11))
    world.mail_ok = False
    await world.run(local(1, 20, day=11))
    world.mail_ok = True
    await world.run(local(9, day=11))
    assert world.told() == []


async def test_KNOWN_LIMIT_critical_call_cancelled_while_the_mini_is_off_still_reminds(world):
    """Accepted: nobody is there to withdraw what the push service already holds. The quiet push says it may be out of date."""
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(13))
    world.mini = False
    world.events.clear()
    await world.run(local(16))
    assert [t for t, _ in world.told()] == [local(14), local(14, 45)]
    assert world.quiet() and world.quiet()[0] < local(14)


# ---- Ayman
async def test_he_acts_first_quiet(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(12))
    (item,) = await world.items()
    async with world.db.write() as c:
        await store.owner_acted(c, item["id"], world.now)
    await world.run(local(16))
    assert world.told() == []


async def test_an_agent_closing_a_critical_call_does_not_silence_it(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(12))
    (item,) = await world.items()
    async with world.db.write() as c:
        await store.close(c, item["id"], "prepared", "some-agent", world.now)
    await world.run(local(16))
    assert len(world.told()) == 2


async def test_stop_with_reminders_queued_none_arrive(world):
    world.events += [
        Ev("e", local(15), critical=True),
        Ev("f", local(16), alert=False),
        Ev("g", local(12), alert=False),
    ]
    await world.run(local(12, 30))
    assert len(world.told()) == 1
    assert await world.sender.stop(world.now) == 0
    world.events[0].rsvps = 1
    await world.run(local(17))
    assert len(world.told()) == 1


async def test_stop_says_when_the_push_service_did_not_answer(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(12))
    world.push.down = True
    assert await world.sender.stop(world.now) == 2
    await world.run(local(12, 10))
    world.push.down = False
    await world.run(local(16))
    assert world.told() == []  # withdrawn as soon as it could be


async def test_after_stop_ordinary_news_is_held_until_resume_and_critical_is_not(world):
    world.events += [
        Ev("ord", local(18), title="Harbor Cafe"),
        Ev("crit", local(19), critical=True),
    ]
    await world.run(local(11))
    await world.sender.stop(world.now)
    world.events[0].start = local(18, 30)
    world.events[1].start = local(19, 30)
    await world.run(local(11, 5))
    assert [x for _, x in world.told()] == ["Moved: Wed Feb 10 7:30 PM Blue Kite call"]
    await world.sender.resume(world.now)
    await world.run(local(11, 7))
    assert world.told()[-1][1] == "Moved: Wed Feb 10 6:30 PM Harbor Cafe"


# ---- the two days a year with another length
@pytest.mark.parametrize(
    ("month", "day", "utc_hour"), [(3, 14, 14), (11, 7, 15)], ids=["march", "november"]
)
async def test_dst_change_day(db, month, day, utc_hour):
    """2027-03-14 (23 h) and 2027-11-07 (25 h): a 9:00 call is reminded at 8:00 and 8:45 of the new wall clock."""
    from tests.items.conftest import FakePush

    now = local(20, day=day - 1, month=month)
    w = World(db, FakePush(now), now)
    await w.watch()
    start = local(9, day=day, month=month)
    assert start.hour == utc_hour
    w.events.append(Ev("e", start, critical=True))
    await w.run(local(10, day=day, month=month))
    text = "9:00 AM Blue Kite call"
    assert w.told() == [
        (local(8, day=day, month=month), text),
        (local(8, 45, day=day, month=month), text),
    ]
