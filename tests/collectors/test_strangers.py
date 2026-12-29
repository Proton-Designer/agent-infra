"""What somebody he does not know can make the hub do: a line, two pushes a day at most, and nothing at night."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hub.items import store
from tests.collectors.conftest import (
    AIRLINE,
    FRIEND,
    STRANGER,
    event,
    local,
    mail,
    make_world,
    move,
)

MIN = timedelta(minutes=1)
TITLES = "items_push_titles"
NIGHT = local(3, day=11)


def later(e, start, updated) -> None:
    """Moved, whoever's it is and whatever he answered."""
    new = event(e["id"], start)
    e.update(start=new["start"], end=new["end"], updated=store.iso(updated))


async def test_a_strangers_flight_mails_at_night_ring_nobody_and_two_a_day_at_most(world):
    """The review of 29 Dec: six of them at 03:00 were six pushes at 03:00, outside the day's budget."""
    await world.set(TITLES, "on")
    await world.run(local(2, 55, day=11))
    for i in range(1, 7):
        world.google.deliver(mail(f"Flight ZZ{i}00 on Feb 11 has been cancelled", STRANGER))
    world.google.deliver(mail("Your trip has changed", STRANGER))  # not a word the hub can use
    await world.run(local(6, 55, day=11))
    assert world.told() == []
    await world.run(local(7, 55, day=11))
    assert len(world.told()) == 2
    assert not [i for i in await world.items() if i["severity"] == "critical"]
    await world.run(local(8, 5, day=11))
    (digest,) = world.told()[2:]
    assert digest.startswith("Digest:") and digest.count("held back: ") == 5


@pytest.mark.parametrize("words", ["has been cancelled", "is delayed", "new gate C42"])
async def test_no_wording_makes_a_strangers_flight_critical(world, words):
    await world.run(NIGHT - MIN)
    world.google.deliver(mail(f"Flight AB1234 on Feb 11 {words}", STRANGER))
    world.google.deliver(mail(f"Flight AB1235 {words}", STRANGER))
    await world.run(NIGHT + 5 * MIN)
    assert world.told() == [] and not [
        i for i in await world.items() if i["severity"] == "critical"
    ]


async def test_the_same_from_an_airline_on_his_list_rings_at_night(world):
    await world.set("collect_named_people", ["harborair.example"])
    await world.run(NIGHT - MIN)
    world.google.deliver(mail("Flight AB1234 on Feb 11 has been cancelled", AIRLINE))
    await world.run(NIGHT + 2 * MIN)
    assert world.told() == ["Cancelled: flight"]


async def test_a_flight_in_his_calendar_rings_at_night_when_it_moves(world):
    e = event("f", local(9, day=11), "Flight AB1234 to Austin")
    world.events.append(e)
    await world.run(NIGHT - MIN)
    move(e, local(10, day=11), NIGHT)
    await world.run(NIGHT + 2 * MIN)
    assert len(world.told()) == 1


async def test_invitations_of_strangers_share_the_two_and_leave_the_day_to_what_is_his(world):
    invited = [
        event(
            f"s{i}",
            local(15, i),
            organizer={"email": "sam@newcomer.example"},
            attendees=[{"email": "me@example.test", "self": True, "responseStatus": "needsAction"}],
        )
        for i in range(10)
    ]
    his = event("mine", local(16), "Dentist")
    world.events += [*invited, his]
    await world.run(local(10, 3))
    before = len(world.told())
    for i, e in enumerate(invited):
        later(e, local(17, i), local(10, 3))
    await world.run(local(10, 10))
    assert len(world.told()) - before == 2
    later(his, local(18), local(10, 10))
    await world.run(local(10, 20))
    assert len(world.told()) - before == 3
    # he said yes to one: it is his now
    invited[0]["attendees"][0]["responseStatus"] = "accepted"
    later(invited[0], local(19), local(10, 20))
    await world.run(local(10, 30))
    assert len(world.told()) - before == 4


async def test_his_own_lines_come_first_in_the_digest_whatever_strangers_send(world):
    await world.set("collect_named_people", ["bluekite.example"])
    await world.set(TITLES, "on")
    await world.run(local(10, 3))
    for i in range(15):
        world.google.deliver(mail(f"Flight ZZ{i + 10} on Feb 10 has been cancelled", STRANGER))
    await world.run(local(12))
    world.google.deliver(mail("Contract", FRIEND))
    await world.run(local(18, 5))
    digest = world.told()[-1]
    assert digest.splitlines()[1].startswith("Mail from someone on your lists")
    assert digest.endswith("more on the hub")
    items = await world.items()
    line = await world.db.fetchone(
        "SELECT body FROM messages WHERE room_id='dm:ayman:system' AND body LIKE 'Digest:%'"
        " ORDER BY seq DESC LIMIT 1"
    )
    assert line is not None and len(line["body"].splitlines()) == 1 + 1 + 13  # every one of them
    assert len(items) == 16


async def test_another_address_of_a_listed_ones_domain_is_a_stranger(world):
    """A list may hold one address at a domain many people share: only that one may change its flight."""
    await world.set("collect_named_people", ["alice@shared.example"])
    world.google.deliver(mail("Flight AB1234 on Feb 11: gate C40", "Alice <alice@shared.example>"))
    await world.run(NIGHT - MIN)
    world.google.deliver(
        mail("Flight AB1234 on Feb 11 has been cancelled", "Bob <bob@shared.example>")
    )
    await world.run(NIGHT + 5 * MIN)
    assert world.told() == []
    world.google.deliver(
        mail("Flight AB1234 on Feb 11: new gate C42", "Alice <alice@shared.example>")
    )
    await world.run(NIGHT + 7 * MIN)
    assert world.told() == ["Gate C42: flight"]


async def test_a_sender_taken_off_his_list_rings_no_more_at_night(world):
    await world.set("collect_named_people", ["harborair.example"])
    world.google.deliver(mail("Flight AB1234 on Feb 11: gate C40"))
    await world.run(NIGHT - MIN)
    await world.set("collect_named_people", [])
    world.google.deliver(mail("Flight AB1234 on Feb 11 has been cancelled"))
    await world.run(NIGHT + 5 * MIN)
    assert world.told() == []


async def test_an_airline_he_puts_on_a_list_later_rings_at_night_when_it_cancels(world):
    world.google.deliver(mail("Flight AB1234 on Feb 11 is delayed"))
    await world.run(NIGHT - MIN)
    assert world.told() == ["Delayed: flight"]  # by day, as a stranger's
    await world.set("collect_named_people", ["harborair.example"])
    world.google.deliver(mail("Flight AB1234 on Feb 11 has been cancelled"))
    await world.run(NIGHT + 2 * MIN)
    assert world.told()[1:] == ["Cancelled: flight"]


async def test_his_own_meeting_stays_his_when_a_second_calendar_has_it_as_an_invitation(db):
    mine = event("mine", local(16), "Dentist")
    copy = event(
        "copy",
        local(16),
        "Dentist",
        iCalUID=mine["iCalUID"],
        updated="2027-01-02T00:00:00.000Z",
        organizer={"email": "me@example.test"},
        attendees=[{"email": "work@example.test", "self": True, "responseStatus": "needsAction"}],
    )
    w = make_world(db, local(10), calendars=("primary", "work@example.test"))
    w.google.calendars = {"primary": [mine], "work@example.test": [copy]}
    await w.run(local(10, 3))
    for i in (1, 2):  # the strangers' two of the day are used up
        w.google.deliver(mail(f"Flight ZZ{i}00 on Feb 10 has been cancelled", STRANGER))
    await w.run(local(10, 6))
    before = len(w.told())
    assert before == 2
    for e in (mine, copy):
        later(e, local(18), local(10, 6))
    await w.run(local(10, 12))
    assert w.told()[before:] == ["Moved: Wed Feb 10 6:00 PM event"]


async def test_a_call_he_accepted_stays_his_when_its_organizer_moves_it_and_google_asks_him_again(
    world,
):
    him = {"email": "me@example.test", "self": True, "responseStatus": "accepted"}
    calls = [
        event(
            f"c{i}",
            local(15, i),
            organizer={"email": "sam@newcomer.example"},
            attendees=[dict(him)],
        )
        for i in range(3)
    ]
    world.events += calls
    await world.run(local(10, 3))
    for i, e in enumerate(calls):
        e["attendees"][0]["responseStatus"] = "needsAction"
        later(e, local(17, i), local(10, 3))
    await world.run(local(10, 10))
    assert len(world.told()) == 3  # not two for all strangers together
