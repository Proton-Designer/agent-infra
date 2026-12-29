"""What outside text leaves behind: nothing in a log, and nothing in a table beyond the title of an item."""

from __future__ import annotations

from typing import Any

import pytest

from hub.collectors import gmail
from tests.collectors.conftest import AIRLINE, FRIEND, MARK, STRANGER, event, local, mail


async def test_no_trace_of_what_is_not_an_item(world, caplog):
    caplog.set_level("DEBUG", logger="hub")
    await world.set("collect_named_people", ["bluekite.example"])
    mails: list[tuple[str, str, dict[str, Any]]] = [
        (f"Your password {MARK}", FRIEND, {}),
        (f"[HUB] {MARK}", STRANGER, {}),
        (f"News {MARK}", STRANGER, {"List_Id": "<x>"}),
        (f"A question {MARK}", f"{MARK} <{MARK}@newcomer.example>", {}),
        (f"Forged {MARK}", FRIEND, {"auth_results": None}),
        # items: their title is kept, never the body or who sent it
        ("Hello", FRIEND, {"body": MARK}),
        ("Your trip has changed", AIRLINE, {"body": f"{MARK} AB1234 Feb 10 gate C42 {MARK}"}),
        ("Your trip has changed", AIRLINE, {"body": MARK}),
        ("Invitation: call", FRIEND, {"body": MARK, "ics": f"BEGIN:VEVENT\nSUMMARY:{MARK}\n"}),
    ]
    for subject, sender, more in mails:
        world.google.deliver(mail(subject, sender, **more))
    world.events.append(
        event("e", local(15), description=MARK, organizer={"email": f"{MARK}@x.example"})
    )
    await world.run(local(10, 5))
    assert len(await world.items()) == 5
    everything = await world.dump() + caplog.text + "".join(world.told())
    for word in (MARK, "newcomer.example", "robin@", "trips@", "password"):
        assert word not in everything.lower(), word


async def test_an_error_while_reading_a_mail_does_not_show_the_mail(world, caplog, monkeypatch):
    """And the one odd mail does not hold up the next."""
    real = gmail.travel.parse

    def broken(text, at):
        if MARK in text:
            raise RuntimeError(text)
        return real(text, at)

    monkeypatch.setattr(gmail.travel, "parse", broken)
    world.google.deliver(mail(f"Your trip has changed {MARK}"))
    world.google.deliver(mail("Your trip has changed"))
    await world.run(local(10, 3))
    assert "RuntimeError" in caplog.text and MARK not in caplog.text
    assert len(await world.items()) == 1
    assert await world.counted() == 1


@pytest.mark.parametrize("which", ["gmail", "calendar"])
async def test_a_bug_in_one_collector_is_logged_by_its_name_only(world, caplog, monkeypatch, which):
    async def broken(*a):
        raise RuntimeError(MARK)

    monkeypatch.setattr(f"hub.collectors.loop.{which}.run_once", broken)
    world.events.append(event("e", local(15)))
    world.google.deliver(mail("Your trip has changed"))
    await world.run(local(10, 3))
    assert "RuntimeError" in caplog.text and MARK not in caplog.text
    assert len(await world.items()) == 1  # the other one went on
