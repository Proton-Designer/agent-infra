"""The sources: what is queued, several accounts, Drive, the calendar, Disconnect, crashes and two passes at once."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hub.collectors import config, gmail
from hub.collectors.google import GoogleError
from hub.collectors.loop import PURGE_EVERY
from hub.rooms.errors import HubError
from hub.sources import drive, hand, queue, registry, service
from hub.sources.base import Pointer
from hub.sources.registry import keychain_item
from tests.collectors.conftest import AIRLINE, FRIEND, STRANGER, event, local, mail
from tests.sources.conftest import AGENT, HIM, MIN, SEC, TZ, Town, choose_account, make_town

H = timedelta(hours=1)
MAIL, BUSINESS = "gmail-personal", "gmail-business"


async def test_with_nothing_connected_and_sorting_off_nothing_is_written(db):
    w = make_town(db, local(10), mode="off", sorter="off")
    before = await w.dump()
    w.google.deliver(mail("Your trip has changed"))
    for _ in range(3):
        await w.later()
    assert await w.dump() == before
    assert w.google.calls == [] and w.business.calls == []


async def test_without_a_chosen_account_sorting_stays_off(db):
    w = make_town(db, local(10), mode="off")
    await w.connect("gmail-business", "drive")
    await w.later()
    assert await config.sorter_mode(db, w.cfg) == "off"
    assert w.business.calls == [] and w.drive.calls == []
    await w.set("sorter_account", "/somewhere/else")  # not one the hub offers
    assert await config.sorter_mode(db, w.cfg) == "off"
    await choose_account(w)
    await w.later()
    assert await config.sorter_mode(db, w.cfg) == "on"
    assert w.business.calls and w.drive.calls


# ---- Gmail -----------------------------------------------------------------------------------
async def test_a_mail_that_cannot_be_judged_is_counted_in_every_mailbox(
    connected: Town, monkeypatch, caplog
):
    judge = gmail.rules.judge

    def odd(m: Any, *a: Any) -> Any:
        if m.header("Subject") == ["Odd one"]:
            raise RuntimeError("Odd one")
        return judge(m, *a)

    monkeypatch.setattr(gmail.rules, "judge", odd)
    for box in (connected.google, connected.business):
        box.deliver(mail("Odd one", STRANGER))
        box.deliver(mail("Lunch?", STRANGER))
    await connected.turn()
    for source_id in (MAIL, BUSINESS):
        assert len(await connected.queued(source_id)) == 1
    assert await hand.private_on(connected.db, connected.now, TZ) == 2
    assert "could not be judged: RuntimeError" in caplog.text and "Odd one" not in caplog.text


async def test_every_new_mail_is_queued_but_those_that_leave_no_trace(connected: Town):
    g = connected.google
    kept = [
        g.deliver(mail("Your trip has changed")),
        g.deliver(mail("Lunch?", STRANGER)),
        g.deliver(mail("Big news", STRANGER, List_Id="x")),
        g.deliver(mail("Note to self", to="me@example.test", labels=("SENT", "INBOX"))),
    ]
    g.deliver(mail("Your password reset code"))
    g.deliver(mail("[HUB] from:x room:dm id:1", "Hub <hub@example.test>"))
    g.deliver(mail("Win big", labels=("SPAM",)))
    g.deliver(mail("Old", labels=("TRASH",)))
    g.deliver(mail("My answer", labels=("SENT",)))
    reads = g.calls.count("message")
    await connected.turn()
    assert await connected.queued(MAIL) == kept
    # one reading: no mail is asked for twice
    assert g.calls.count("message") - reads == 6 and g.opened == []
    assert await connected.counted() == 1  # the parts work as before
    # the reset code and the hub's own mail: a number, nothing else
    assert await hand.private_on(connected.db, connected.now, TZ) == 2
    await connected.disconnect(MAIL)
    await service.forget(connected.db, HIM, MAIL)
    assert await hand.private_on(connected.db, connected.now, TZ) == 0


async def test_the_board_gets_the_same_with_and_without_the_queue(connected: Town):
    connected.google.deliver(mail("Your trip has changed"))
    await connected.turn()
    assert [i["title"] for i in await connected.items()] == ["Your trip has changed"]
    assert len(await connected.queued(MAIL)) == 1


async def test_a_part_that_is_off_makes_no_item_but_its_source_is_read_for_the_queue(town: Town):
    await town.set("collect_gmail_mode", "off")
    await town.set("collect_calendar_mode", "off")
    await town.connect("gmail-personal", "calendar")
    await town.later()
    town.events.append(event("e", local(15), updated="2027-02-10T16:30:00.000Z"))
    town.google.deliver(mail("Your trip has changed"))
    town.google.deliver(mail("Lunch?", STRANGER))
    await town.later(10 * MIN)
    assert len(await town.queued(MAIL)) == 2
    assert len(await town.queued("calendar")) == 1
    assert await town.items() == [] and await town.counted() == 0 and town.google.opened == []


async def test_nothing_from_before_the_switch_on_is_queued(town: Town):
    town.google.deliver(mail("Your trip has changed"), at=local(8))
    await town.later()  # the Mail part has read it
    await town.connect("gmail-personal")
    old = town.google.deliver(mail("Sent before, arrived late"), at=local(9))
    new = town.google.deliver(mail("After"), at=town.now + SEC)
    await town.later()
    assert await town.queued(MAIL) == [new] and old != new
    await town.set("sorter_mode", "off")
    await town.later()
    town.google.deliver(mail("While it was off"))
    await town.later()
    await town.set("sorter_mode", "shadow")
    await town.later()  # sorting starts again with this turn
    after = town.google.deliver(mail("On again"), at=town.now + SEC)
    await town.later()
    assert await town.queued(MAIL) == [new, after]


async def test_two_mailboxes_have_their_own_cursors_and_items(connected: Town):
    a = connected.google.deliver(mail("Your trip has changed"))
    connected.business.history_id = 5000
    b = connected.business.deliver(mail("Your flight is delayed to the coast"))
    await connected.turn()
    assert await connected.queued(MAIL) == [a]
    assert await connected.queued(BUSINESS) == [b]
    assert await connected.cursor("mail") == str(connected.google.history_id)
    assert await connected.cursor("gmail:gmail-business") == "5001"
    assert len(await connected.items()) == 2


async def test_signed_out_on_one_account_only(connected: Town):
    connected.business.dead.add("g1")
    for _ in range(12):
        connected.google.deliver(mail("Lunch?", STRANGER))
        await connected.later()
    assert len(await connected.queued(MAIL)) == 12
    assert connected.business.calls.count("history") <= 1  # not asked again with that token
    alarms = {
        r["name"]: r["alarm"] for r in await connected.db.fetchall("SELECT * FROM collectors")
    }
    assert alarms == {"mail": 0, "calendar": 0, "drive:drive": 0, "gmail:gmail-business": 1}
    connected.business.token["gmail"] = "g2"  # he signed in again
    connected.business.deliver(mail("Back"))
    await connected.later()
    assert len(await connected.queued(BUSINESS)) == 1


async def test_a_rate_limit_waits_longer_and_loses_nothing(connected: Town):
    connected.business.fail["history"] = GoogleError("rate_limited", "http_429")
    connected.business.deliver(mail("Lunch?", STRANGER))
    before = connected.business.calls.count("history")
    for _ in range(10):
        await connected.later(30 * SEC)
    assert connected.business.calls.count("history") - before <= 4  # 60, 120, 240 s apart
    del connected.business.fail["history"]
    await connected.later(10 * MIN)
    assert len(await connected.queued(BUSINESS)) == 1


@pytest.mark.parametrize("source", [MAIL, BUSINESS])
async def test_a_crash_in_the_middle_keeps_cursor_and_pointers_together(
    connected: Town, monkeypatch, source
):
    g, name = (
        (connected.google, "mail")
        if source == MAIL
        else (connected.business, "gmail:gmail-business")
    )
    sent = [g.deliver(mail(f"Lunch {i}?", STRANGER)) for i in range(3)]
    cursor = await connected.cursor(name)
    real, n = queue.put, 0

    async def breaks(*a: Any) -> bool:
        nonlocal n
        n += 1
        if n == 2:
            raise RuntimeError("the power went")
        return await real(*a)

    monkeypatch.setattr(queue, "put", breaks)
    await connected.turn()
    assert await connected.queued(source) == [] and await connected.cursor(name) == cursor
    monkeypatch.setattr(queue, "put", real)
    await connected.later()
    assert await connected.queued(source) == sent


async def test_two_passes_at_once_queue_each_mail_once(connected: Town):
    sent = [connected.google.deliver(mail(f"Lunch {i}?", STRANGER)) for i in range(7)]
    args = (
        connected.db,
        connected.collectors.sender,
        connected.google,
        connected.now,
        connected.cfg,
    )
    await asyncio.gather(gmail.run_once(*args), gmail.run_once(*args))
    assert await connected.queued(MAIL) == sorted(sent)
    assert await connected.counted() == 7


@pytest.mark.parametrize("source", [MAIL, BUSINESS])
async def test_disconnect_during_a_pass_nothing_is_written_after_it(connected: Town, source):
    g, name = (
        (connected.google, "mail")
        if source == MAIL
        else (connected.business, "gmail:gmail-business")
    )
    for i in range(3):
        g.deliver(mail(f"Your trip has changed {i}"))
    real, asked = g.message, 0

    async def then_disconnect(message_id: str, full: bool) -> dict[str, Any]:
        nonlocal asked
        asked += 1
        if asked == 2:
            await connected.disconnect(source)
        return await real(message_id, full)

    g.message = then_disconnect  # type: ignore[method-assign]
    await connected.turn()
    assert asked == 2  # not one mail more
    assert await connected.queued(source) == [] and await connected.items() == []
    assert await connected.cursor(name) is None
    calls = len(g.calls)
    await connected.later(10 * MIN)
    assert len(g.calls) == calls if source == BUSINESS else g.calls[calls:].count("history") == 0
    # connected again it starts at now: what came meanwhile is not read
    g.message = real  # type: ignore[method-assign]
    await connected.connect(source)
    await connected.later()  # the first pass: from now on
    new = g.deliver(mail("Lunch?", STRANGER), at=connected.now + SEC)
    await connected.later()
    assert await connected.queued(source) == [new]


async def test_disconnecting_one_that_only_the_part_read_stops_it_too(town: Town):
    await town.disconnect("gmail-personal")  # never connected, the Mail part reads it
    town.google.deliver(mail("Your trip has changed"))
    calls = town.google.calls.count("history")
    await town.later()
    assert town.google.calls.count("history") == calls and await town.items() == []


async def test_forget_takes_what_was_stored_and_only_when_it_is_off(connected: Town):
    connected.google.deliver(mail("Lunch?", STRANGER))
    await connected.turn()
    with pytest.raises(HubError, match="disconnect it first"):
        await service.forget(connected.db, HIM, MAIL)
    await connected.disconnect(MAIL)
    held = []

    async def hook(c: Any, source_id: str) -> int:
        held.append(source_id)
        return 2

    service.on_forget(hook)
    try:
        assert await service.forget(connected.db, HIM, MAIL) == 3
    finally:
        service.FORGET.remove(hook)
    assert held == [MAIL] and await connected.queue(MAIL) == []
    said = await connected.db.fetchall(
        "SELECT action, target, detail FROM audit_log WHERE action LIKE 'board.source%' ORDER BY rowid"
    )
    assert said[-1]["target"] == MAIL and '"rows": 3' in said[-1]["detail"]


async def test_only_he_connects_disconnects_and_forgets(town: Town):
    for press in (
        service.connect(town.db, AGENT, MAIL, town.accounts, town.now),
        service.disconnect(town.db, AGENT, MAIL, town.now),
        service.forget(town.db, AGENT, MAIL),
        service.sources(town.db, AGENT, town.accounts, town.cfg),
    ):
        with pytest.raises(HubError) as e:
            await press
        assert e.value.status_code == 403
    with pytest.raises(HubError, match="choose at least one chat"):
        await service.connect(town.db, HIM, "imessage", town.accounts, town.now)
    with pytest.raises(HubError, match="no such source"):
        await service.connect(town.db, HIM, "school-outlook", town.accounts, town.now)
    assert await town.db.fetchall("SELECT * FROM sources") == []


async def test_connect_without_a_sign_in_changes_nothing(town: Town):
    town.business.token["gmail"] = ""
    assert not await service.connect(town.db, HIM, BUSINESS, town.accounts, town.now)
    assert await town.db.fetchall("SELECT * FROM sources") == []


async def test_finished_pointers_go_after_the_days_he_chose(connected: Town):
    connected.google.deliver(mail("Lunch?", STRANGER))
    await connected.turn()
    async with connected.db.write() as c:
        await queue.take(c, connected.now + H, MIN, H, 10, "b")
        await queue.done(c, "b")
    await connected.set("board_keep_days", "2")
    connected.now += PURGE_EVERY
    await connected.turn()
    assert await connected.queued(MAIL)
    connected.now += 3 * PURGE_EVERY
    await connected.turn()
    assert await connected.queued(MAIL) == []


async def test_an_event_still_ahead_is_not_sorted_again_when_old_pointers_go(connected: Town):
    start = connected.now + 20 * PURGE_EVERY
    connected.events.append(event("e", start, updated=connected.now.isoformat()))
    connected.now += 7 * H  # the pass that looks 30 days ahead
    await connected.turn()
    async with connected.db.write() as c:
        await queue.take(c, connected.now + H, MIN, H, 10, "b")
        await queue.done(c, "b")
    before = await connected.queued("calendar")
    assert len(before) == 1
    await connected.set("board_keep_days", "1")
    for _ in range(3):
        connected.now += 2 * PURGE_EVERY
        await connected.turn()
    assert await connected.queued("calendar") == before
    assert [r["state"] for r in await connected.queue("calendar")] == ["done"]


# ---- Drive -----------------------------------------------------------------------------------
async def test_drive_starts_at_now_and_queues_one_entry_a_burst(town: Town):
    town.now = local(10, 5)
    town.drive.now = local(9)
    town.drive.edit("old")
    await town.connect("drive")
    await town.later()
    assert await town.queued("drive") == []
    d = town.drive
    start = town.now
    d.edit("f1", at=start + SEC)
    d.edit("f1", at=start + 60 * SEC)
    await town.later(2 * MIN)
    d.edit("f1", at=start + 3 * MIN)
    await town.later(2 * MIN)
    (row,) = await town.queue("drive")
    assert row["thread_id"] == "f1" and row["outside_id"].startswith("f1@")
    assert row["arrived_at"] == _iso(start + 3 * MIN)  # the burst grew
    d.changed.append(dict(d.changed[-1]))  # the same change told again
    d.edit("f1", at=start + 20 * MIN)
    await town.later(20 * MIN)
    assert len(await town.queue("drive")) == 2


async def test_a_change_after_the_file_was_sorted_is_news_of_its_own(connected: Town):
    d, at = connected.drive, connected.now
    d.edit("f1", at=at)
    await connected.turn()
    async with connected.db.write() as c:
        assert await queue.take(c, connected.now + H, MIN, H, 10, "b")
        await queue.done(c, "b")
    d.edit("f1", at=at + MIN)
    await connected.later(2 * MIN)
    assert [r["state"] for r in await connected.queue("drive")] == ["done", "waiting"]


def _iso(at: Any) -> str:
    from hub.items.store import iso

    return iso(at)


async def test_drive_leaves_out_folders_trash_removed_and_the_hubs_own_edits(connected: Town):
    d, at = connected.drive, connected.now
    d.edit("folder", at=at, mimeType=drive.FOLDER)
    d.edit("gone", at=at, trashed=True)
    d.edit(
        "own", at=at, lastModifyingUser={"emailAddress": "Indexer@brain.iam.gserviceaccount.com"}
    )
    d.changed.append({"fileId": "lost", "removed": True})
    d.changed.append({"fileId": "odd", "file": {"modifiedTime": "not a time"}})
    d.edit("shared", at=local(8), sharedWithMeTime=_iso(at))  # old file, shared now
    d.edit("new", at=at)
    await connected.turn()
    assert [r["thread_id"] for r in await connected.queue("drive")] == ["new", "shared"]
    assert await connected.cursor("drive:drive") == str(len(d.changed))


async def test_an_odd_drive_change_does_not_hold_the_cursor(connected: Town, caplog):
    d = connected.drive
    d.changed.append(
        {"fileId": "odd", "file": {"modifiedTime": _iso(connected.now), "lastModifyingUser": "Secret Name"}}
    )  # fmt: skip
    d.edit("fine", at=connected.now)
    await connected.turn()
    assert [r["thread_id"] for r in await connected.queue("drive")] == ["fine"]
    assert await connected.cursor("drive:drive") == str(len(d.changed))
    assert "AttributeError" in caplog.text and "Secret" not in caplog.text


async def test_a_page_token_google_no_longer_takes_starts_again_at_now(connected: Town, caplog):
    d = connected.drive
    d.edit("lost", at=connected.now)
    d.oldest_change = len(d.changed)
    await connected.turn()
    assert "page token is no longer taken" in caplog.text
    assert await connected.queued("drive") == []
    d.edit("next", at=connected.now)
    await connected.later()
    assert [r["thread_id"] for r in await connected.queue("drive")] == ["next"]


async def test_drive_pages_move_the_cursor_with_their_files(connected: Town, monkeypatch):
    d = connected.drive
    for i in range(7):  # three pages of 3
        d.edit(f"f{i}", at=connected.now)
    first = await connected.cursor("drive:drive")
    real = d.changes

    async def breaks(token: str) -> dict[str, Any]:
        if int(token) >= int(first or 0) + 3:
            raise GoogleError("transient", "http_500")
        return await real(token)

    d.changes = breaks  # type: ignore[method-assign]
    await connected.turn()
    assert len(await connected.queue("drive")) == 3
    assert await connected.cursor("drive:drive") == str(int(first or 0) + 3)
    d.changes = real  # type: ignore[method-assign]
    await connected.later()
    assert len(await connected.queue("drive")) == 7

    async def fails(*a: Any) -> bool:
        raise RuntimeError("the power went")

    d.edit("late", at=connected.now)
    cursor = await connected.cursor("drive:drive")
    monkeypatch.setattr(queue, "burst", fails)
    await connected.later()
    assert await connected.cursor("drive:drive") == cursor


async def test_drive_disconnect_during_a_pass(connected: Town):
    d = connected.drive
    d.edit("f", at=connected.now)
    real = d.changes

    async def then_disconnect(token: str) -> dict[str, Any]:
        got = await real(token)
        await connected.disconnect("drive")
        return got

    d.changes = then_disconnect  # type: ignore[method-assign]
    await connected.turn()
    assert await connected.queued("drive") == [] and await connected.cursor("drive:drive") is None


async def test_two_drive_passes_at_once(connected: Town):
    for i in range(5):
        connected.drive.edit(f"f{i}", at=connected.now)
    args = (connected.db, connected.drive, connected.now, connected.cfg)
    await asyncio.gather(
        drive.run_once(*args, name="drive:drive"), drive.run_once(*args, name="drive:drive")
    )
    assert len(await connected.queue("drive")) == 5


# ---- the calendar ----------------------------------------------------------------------------
def _changed(town: Town) -> str:
    return _iso(town.now)


async def test_new_and_changed_events_are_queued_and_items_stay_as_they_were(connected: Town):
    connected.events.append(event("old", local(15), updated="2027-01-01T00:00:00.000Z"))
    connected.events.append(event("e", local(16), updated=_changed(connected)))
    await connected.later()
    first = await connected.queued("calendar")
    assert [q.partition("@")[0] for q in first] == ["primary/e"]
    assert len(await connected.items()) == 2  # the calendar keeps making items
    await connected.later()  # listed again: not news
    connected.events[1]["updated"] = _changed(connected)  # somebody answered the invitation
    await connected.later()
    assert await connected.queued("calendar") == first
    connected.events[1].update(summary="Moved call", updated=_changed(connected))
    await connected.later()
    assert len(await connected.queued("calendar")) == 2


async def test_an_edited_series_is_queued_once(connected: Town):
    def date(day: int, start_hour: int = 15) -> dict[str, Any]:
        at = local(start_hour, day=day)
        return event(
            f"s_{day}",
            at,
            updated=_changed(connected),
            recurringEventId="s",
            originalStartTime={"dateTime": _iso(local(15, day=day))},
        )

    connected.events.extend([date(10), date(11), date(12)])
    await connected.later()
    assert len(await connected.queued("calendar")) == 1
    connected.events[1] = date(11, 17)  # one date moved
    await connected.later()
    rows = await connected.queue("calendar")
    assert len(rows) == 2 and {r["thread_id"] for r in rows} == {"primary/s"}


async def test_a_second_calendar_account_calls_nothing_of_the_first_off(town: Town):
    """The catalogue has one calendar; the collector takes any account."""
    from hub.collectors import calendar
    from hub.items import store

    town.events.append(event("a", local(15)))
    await town.later()
    other = town.business
    other.calendars["primary"] = [event("b", local(16), title="Other call")]
    async with town.db.write() as c:
        await store.collector_on(c, "calendar:second", town.now)
    args = (town.db, town.collectors.sender, other, town.now, town.cfg)
    for _ in range(2):
        await calendar.run_once(*args, name="calendar:second")
    await town.later()
    assert len(states := [i["state"] for i in await town.items()]) == 2
    assert "cancelled" not in states and "closed" not in states


async def test_calendar_disconnect_during_a_pass(connected: Town):
    connected.events.append(event("e", local(15), updated=_changed(connected)))
    real = connected.google.events

    async def then_disconnect(*a: Any) -> dict[str, Any]:
        got = await real(*a)
        await connected.disconnect("calendar")
        return got

    connected.google.events = then_disconnect  # type: ignore[method-assign]
    await connected.later()
    assert await connected.queued("calendar") == [] and await connected.items() == []
    assert await connected.cursor("calendar") is None
    calls = connected.google.calls.count("events")
    await connected.later(10 * MIN)
    assert connected.google.calls.count("events") == calls


# ---- what the sorter gets --------------------------------------------------------------------
async def pointers(town: Town, source_id: str) -> list[Pointer]:
    async with town.db.write() as c:
        got = await queue.take(c, town.now + H, MIN, H, 100, "b")
    return [p for p in got if p.source_id == source_id]


async def test_the_words_come_back_only_when_they_are_asked_for(connected: Town):
    big = "word " * 210_000  # 1 MB
    connected.google.deliver(mail("Big one", STRANGER, body=big))
    odd = "a\u200bb\u202ec\u3164d \ud800 \x00e\U000e0041f"
    html = f"<p>{odd.replace(chr(0xD800), '')}</p><script>x()</script>"  # bytes hold no surrogate
    connected.google.deliver(mail(f"Odd {odd}", STRANGER, html=html))
    await connected.turn()
    ptrs = await pointers(connected, MAIL)
    source = await connected.sources.build(connected.db, MAIL)
    one, two = await source.fetch(ptrs)
    assert len(one.text) <= 8000 and one.title == "Big one" and one.sender.startswith("Sam")
    assert two.text == "abcd  ef" and two.title == "Odd abcd ef"
    assert "word" not in repr(one) and "Big one" not in f"{one}"


async def test_a_mail_that_is_gone_or_in_the_trash_by_now_is_left_out(connected: Town):
    a = connected.google.deliver(mail("One", STRANGER))
    b = connected.google.deliver(mail("Two", STRANGER))
    await connected.turn()
    ptrs = await pointers(connected, MAIL)
    connected.google.box = [(h, m) for h, m in connected.google.box if m["id"] != a]
    connected.google.box[0][1]["labelIds"] = ["TRASH"]
    assert [p.outside_id for p in ptrs] == [a, b]
    assert await (await connected.sources.build(connected.db, MAIL)).fetch(ptrs) == []


async def test_drive_text_only_of_docs_and_plain_text(connected: Town):
    d = connected.drive
    d.edit("doc", at=connected.now, name="Plan")
    d.edit("txt", at=connected.now, mimeType="text/plain", size="12")
    d.edit("pdf", at=connected.now, mimeType="application/pdf", name="Scan")
    d.edit("deleted", at=connected.now)
    d.texts = {"doc": "the plan " * 5000, "txt": "plain words", "pdf": "never read"}
    await connected.turn()
    ptrs = await pointers(connected, "drive")
    del d.files["deleted"]
    got = {
        m.thread_id: m
        for m in await (await connected.sources.build(connected.db, "drive")).fetch(ptrs)
    }
    assert set(got) == {"doc", "txt", "pdf"}
    assert (
        len(got["doc"].text) <= 8000 and got["doc"].title == "Plan" and got["doc"].sender == "Robin"
    )
    assert got["txt"].text == "plain words"
    assert got["pdf"].text == "A file of type application/pdf."
    assert sorted(d.opened) == ["doc", "txt"]


async def test_an_event_comes_back_with_its_words(connected: Town):
    connected.events.append(
        event(
            "e",
            local(15),
            updated=_changed(connected),
            location="Room 4",
            description="<b>Bring the deck</b>",
        )
    )
    await connected.later()
    ptrs = await pointers(connected, "calendar")
    (got,) = await (await connected.sources.build(connected.db, "calendar")).fetch(ptrs)
    assert got.title == "Blue Kite call" and "Room 4" in got.text and "Bring the deck" in got.text
    assert "<b>" not in got.text


async def test_nothing_is_fetched_after_disconnect(connected: Town):
    from hub.sources.base import SourceError

    connected.google.deliver(mail("One", STRANGER))
    await connected.turn()
    ptrs = await pointers(connected, MAIL)
    source = await connected.sources.build(connected.db, MAIL)
    real = connected.google.message

    async def then_disconnect(message_id: str, full: bool) -> dict[str, Any]:
        await connected.disconnect(MAIL)
        return await real(message_id, full)

    connected.google.message = then_disconnect  # type: ignore[method-assign]
    with pytest.raises(SourceError, match="disconnected"):
        await source.fetch(ptrs)
    calls = len(connected.google.calls)
    with pytest.raises(SourceError, match="disconnected"):
        await source.fetch(ptrs)
    with pytest.raises(SourceError, match="disconnected"):
        await connected.sources.build(connected.db, MAIL)
    assert len(connected.google.calls) == calls


async def test_a_signed_out_fetch_says_so(connected: Town):
    from hub.sources.base import SourceError

    connected.business.deliver(mail("One", STRANGER))
    await connected.turn()
    ptrs = await pointers(connected, BUSINESS)
    connected.business.dead.add("g1")
    with pytest.raises(SourceError) as e:
        await (await connected.sources.build(connected.db, BUSINESS)).fetch(ptrs)
    assert e.value.kind == "signed_out"


def test_the_stored_sign_ins_have_their_own_names():
    assert keychain_item("gmail", "personal") == "agent-hub-collect-gmail"
    assert keychain_item("gmail", "business") == "agent-hub-collect-gmail-business"
    assert keychain_item("drive", "personal") == "agent-hub-collect-drive"
    assert FRIEND and AIRLINE  # the made-up people of tests/collectors


async def test_one_odd_thing_is_handed_on_as_unreadable_and_a_deleted_one_is_gone(caplog):
    at = datetime(2027, 1, 6, 15, tzinfo=UTC)
    every = [Pointer("mail", n, f"t-{n}", at) for n in ("odd", "gone", "none")]

    async def read(p: Pointer):
        if p.outside_id == "odd":
            raise KeyError("the words of a stranger")
        if p.outside_id == "gone":
            raise GoogleError("gone", "deleted")
        return None

    [m] = await registry.fetch_each("mail", every, read)
    assert (m.outside_id, m.thread_id, m.at, m.unreadable) == ("odd", "t-odd", at, True)
    assert (m.sender, m.title, m.text) == ("", "", "")
    assert "stranger" not in caplog.text and "KeyError" in caplog.text
