"""What a stranger can write, and what a pass that stops half way leaves behind."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from hub.collectors import gmail
from hub.collectors.google import GoogleError
from hub.items import store
from tests.collectors.conftest import AIRLINE, FRIEND, STRANGER, event, local, mail
from tests.collectors.test_cases import guests, ics

MIN = timedelta(minutes=1)
LIMIT = GoogleError("rate_limited", "http_429")
FLIGHT = "Flight to Dallas (AB 1234)"


# ---- a stranger
@pytest.mark.parametrize("subject", ["has been cancelled", "is delayed to 11:45 PM"])
@pytest.mark.parametrize("stranger_first", [False, True])
async def test_a_stranger_cannot_touch_a_flight_in_his_calendar(world, subject, stranger_first):
    booked = event("fl", local(18), FLIGHT, eventType="fromGmail")
    forged = mail(f"Flight AB1234 on Feb 10 {subject}", STRANGER)
    if stranger_first:
        world.google.deliver(forged)
        await world.run(local(10, 5))
        world.events.append(booked)
    else:
        world.events.append(booked)
        await world.run(local(10, 5))
        world.google.deliver(forged)
    await world.run(local(18))
    (his,) = [i for i in await world.items() if i["kind"] == "calendar"]
    assert (his["state"], his["start_at"]) == ("open", store.iso(local(18)))
    phone = [(at, text) for at, _, text in world.push.phone]
    assert (local(17), "6:00 PM flight") in phone and (local(17, 45), "6:00 PM flight") in phone


async def test_the_airline_takes_a_flight_back_from_a_stranger_who_wrote_first(world):
    await world.set("collect_named_people", ["harborair.example"])
    world.google.deliver(mail("Flight AB1234 on Feb 10 is delayed to 11:45 PM", STRANGER))
    await world.run(local(10, 3))
    world.google.deliver(mail("Gate change: flight AB1234 on Feb 10, new gate C42", AIRLINE))
    await world.run(local(10, 5))
    world.events.append(event("fl", local(18), FLIGHT, eventType="fromGmail"))
    await world.run(local(10, 8))
    (his,) = [i for i in await world.items() if i["kind"] == "calendar"]
    assert his["start_at"] == store.iso(local(18)) and '"gate": "C42"' in his["detail"]


async def test_a_copied_message_id_does_not_cancel_the_call(world):
    """Everybody who was invited knows the Message-ID of the invitation."""
    await world.set("collect_named_people", ["bluekite.example"])
    world.events.append(event("call", local(15)))
    copied = "<abc@bluekite.example>"
    world.google.deliver(
        mail("Invitation: x @ y", FRIEND, ics=ics("call@calendar.example"), message_id=copied)
    )
    await world.run(local(10, 3))
    world.google.deliver(
        mail("Flight ZZ99 on Feb 10 has been cancelled", STRANGER, message_id=copied)
    )
    await world.run(local(10, 6))
    (call,) = [i for i in await world.items() if i["kind"] == "calendar"]
    assert call["state"] == "open"
    assert world.told() == ["Cancelled: flight"]


async def test_an_invitation_is_not_critical_by_its_own_words(world):
    await world.set("collect_critical_senders", ["robin@bluekite.example"])
    await world.set("collect_critical_words", ["exam"])
    other = {"organizer": {"email": "sam@newcomer.example"}}
    world.events += [
        event("w", local(15), "Final exam", **other, **guests("needsAction")),
        event("g", local(16), "Hi", **other, **guests("needsAction", "robin@bluekite.example")),
    ]
    await world.run(local(10, 3))
    assert [i["severity"] for i in await world.items()] == ["ordinary", "ordinary"]
    for e, more in zip(world.events, ((), ("robin@bluekite.example",)), strict=True):
        e |= guests("accepted", *more) | {"updated": store.iso(world.now)}  # he said yes
    await world.run(local(10, 6))
    assert [i["severity"] for i in await world.items()] == ["critical", "critical"]


async def test_an_escaped_quote_does_not_open_the_header(world):
    """The local part of the envelope address may hold a quoted string with quotes in it."""
    await world.set("collect_critical_senders", ["bluekite.example"])
    trick = (
        "mx.google.com; spf=pass"
        r' smtp.mailfrom="a\"; dkim=pass header.i=@bluekite.example \"b"@newcomer.example'
    )
    world.google.deliver(mail("Call me", FRIEND, auth_results=trick))
    await world.run(local(10, 3))
    assert await world.items() == []


# ---- a pass that stops
def limited(world, monkeypatch, allowed: int) -> list[str]:
    """Google lets `allowed` mails a minute through. Returns the ids that were read."""
    real, read = world.google.message, []
    spent: dict[Any, int] = {}

    async def message(message_id: str, full: bool):
        minute = world.now.replace(second=0)
        spent[minute] = spent.get(minute, 0) + 1
        if spent[minute] > allowed:
            raise LIMIT
        read.append(message_id)
        return await real(message_id, full)

    monkeypatch.setattr(world.google, "message", message)
    return read


@pytest.mark.parametrize("cursor_lost", [False, True])
async def test_many_mails_after_an_outage_come_in_under_a_rate_limit(
    world, monkeypatch, cursor_lost
):
    for i in range(400):
        world.google.deliver(mail(f"Hello {i}", STRANGER), local(10, 1) + i * timedelta(seconds=10))
    if cursor_lost:
        world.google.oldest_history = world.google.history_id + 1
    world.google.page_size = 100
    world.now = local(12)
    read = limited(world, monkeypatch, 130)
    await world.run(local(12, 40))
    assert await world.counted() == 400
    assert len(set(read)) == 400 and len(read) < 600  # what was done is not done again
    row = await world.db.fetchone("SELECT last_ok, cursor FROM collectors WHERE name='mail'")
    assert row["last_ok"] >= store.iso(local(12, 39)) and row["cursor"].isdigit()


async def test_one_pass_reads_a_limited_number_so_the_senders_clock_goes_on(world):
    for i in range(250):
        world.google.deliver(mail(f"Hello {i}", STRANGER))
    world.google.page_size = 100
    world.google.calls.clear()
    await world.turn()
    assert world.google.calls.count("message") == gmail.READS


async def test_nothing_is_skipped_when_a_batch_was_stored_and_the_next_one_failed(
    world, monkeypatch
):
    for i in range(70):
        world.google.deliver(mail(f"News {i}", STRANGER, List_Id="<x>"))
    world.google.deliver(mail("Your trip has changed"))
    world.google.page_size = 100
    read = limited(world, monkeypatch, 60)
    await world.run(local(10, 1, second=30))
    assert await world.items() == [] and len(read) == 60
    await world.run(local(10, 4))
    assert len(await world.items()) == 1
    # only the unfinished batch was read again, and the body of the travel mail
    assert len(read) == 71 + 10 + 1


async def test_a_message_deleted_while_a_list_is_worked_off(world, monkeypatch):
    """The mark in the cursor is a mail that is gone: the list is read again from the start."""
    for i in range(120):
        world.google.deliver(mail(f"Hello {i}", STRANGER))
    world.google.oldest_history, world.google.page_size = world.google.history_id + 1, 100
    await world.turn()
    assert await world.counted() == 100
    row = await world.db.fetchone("SELECT cursor FROM collectors WHERE name='mail'")
    done = next(i for i, m in world.google.box if row["cursor"].endswith(gmail._hash(m["id"])))
    world.google.box = [b for b in world.google.box if b[0] != done]
    await world.run(local(10, 6))
    assert await world.counted() == 120


class Pages:
    """A history as the test writes it."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = answers

    async def profile(self) -> dict[str, Any]:
        return {"historyId": "99"}

    async def history(self, start: str, page: str | None) -> dict[str, Any]:
        at = int(page or 0)
        more = {"nextPageToken": str(at + 1)} if at + 1 < len(self.answers) else {}
        return {**self.answers[at], "historyId": "50", **more}

    async def messages(self, since: Any, page: str | None) -> dict[str, Any]:
        return {"messages": [{"id": "b"}, {"id": "a"}]}


def record(at: str, *mails: str) -> dict[str, Any]:
    """Without labels: Google's page says that only id and threadId are to be expected."""
    return {"id": at, "messagesAdded": [{"message": {"id": m, "threadId": "t"}} for m in mails]}


async def test_the_cursor_kept_after_each_mail():
    google: Any = Pages({"history": [record("7", "a", "b"), record("9", "c")]})
    new, end = await gmail._new(google, "5", local(9))
    # half a record done is not done
    assert (new, end) == ([("a", "5"), ("b", "7"), ("c", "9")], "50")


async def test_a_history_of_empty_pages_that_does_not_end_is_a_lost_cursor():
    google: Any = Pages(*[{}] * (gmail.PAGES + 1))
    new, end = await gmail._new(google, "5", local(9))
    assert ([m for m, _ in new], end) == (["a", "b"], "99")


async def test_no_write_is_open_while_google_is_asked(world, monkeypatch):
    real = world.google._call

    def call(which, what):
        assert not world.db._write_lock.locked(), what
        real(which, what)

    monkeypatch.setattr(world.google, "_call", call)
    await world.set("collect_named_people", ["bluekite.example"])
    world.events += [event("e", local(15)), event("f", local(16))]
    world.google.deliver(mail("Your trip has changed", body="Flight AB1234 on Feb 10, gate C40."))
    world.google.deliver(mail("Invitation: x", FRIEND, ics=ics("e@calendar.example")))
    await world.run(local(10, 3))
    world.events.pop()  # asked for by its id
    world.google.oldest_history = world.google.history_id + 1
    await world.run(local(10, 6))
    assert {"history", "messages", "message", "profile", "events", "event"} <= set(
        world.google.calls
    )
    assert "cancelled" in [i["state"] for i in await world.items()]
