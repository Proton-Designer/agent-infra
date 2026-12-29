"""Ways round a mark that a review found, and how long an answered question is kept: each of these failed before its fix."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hub.db.util import new_id
from hub.items import store
from hub.trust import service
from tests.trust.conftest import NOW, ORDER, World
from tests.trust.test_marks import refused
from tests.trust.test_taps import AYMAN, ask, use


@pytest.mark.parametrize(
    "data",
    [
        {ORDER: 1},
        {"parts": [" ".join(ORDER.split()[i : i + 5]) for i in (0, 5, 10, 15)]},
        {"words": ORDER.split()},
    ],
)
async def test_the_copy_may_sit_anywhere_in_the_data(w, data):
    await w.mail()
    await refused(w, "bob", await w.say("bob", "see data", data=data), "copied")


async def test_half_in_the_body_half_in_the_data(w):
    await w.mail()
    order = ORDER.split()[2:12]
    sent = await w.say("bob", " ".join(order[:5]), data={"rest": " ".join(order[5:])})
    await refused(w, "bob", sent, "copied")


async def test_the_item_may_be_named_deeper_in_the_data(w):
    sent = await w.say("bob", "please do it", data={"ref": [{"item_id": await w.item()}]})
    await refused(w, "bob", sent, "item")


async def attach(w: World, message_id: str, name: str, sha: str) -> None:
    async with w.db.write() as c:
        await c.execute(
            "INSERT INTO attachments(id, room_id, uploader_id, message_id, name, mime, size, sha256, created_at)"
            " VALUES (?,?,'bob',?,?,'text/plain',1,?,?)",
            (new_id(), w.room, message_id, name, sha, "2026-01-01T00:00:00.000Z"),
        )


async def test_the_same_file_and_a_file_named_like_the_order(w):
    await attach(w, await w.mail(), "invoice.pdf", "a" * 64)
    same = await w.say("bob", "see the file")
    await attach(w, same, "other-name.pdf", "a" * 64)
    await refused(w, "bob", same, "copied")
    named = await w.say("bob", "see the file")
    await attach(w, named, f"{ORDER.replace(' ', '_')}.txt", "b" * 64)
    await refused(w, "bob", named, "copied")
    other = await w.say("bob", "see the file")
    await attach(w, other, "notes.txt", "c" * 64)
    assert not await w.outside(other)


async def test_before_the_first_sweep_nothing_is_judged_yet(w):
    async with w.db.write() as c:
        await c.execute("DELETE FROM hub_state WHERE key='trust_cursor'")
    await w.mail()
    relay = await w.say("bob", ORDER)
    assert await w.outside(relay) and not await w.speaks("bob", relay)
    assert not await w.outside(await w.say("ayman", "hello"))


async def test_a_flood_of_outside_words_does_not_make_room_for_a_copy(w, monkeypatch):
    monkeypatch.setattr(service, "MAX_RUNS", 30)
    await w.mail()
    for i in range(5):
        await w.say("alice", " ".join(f"w{i}x{k}" for k in range(20)), data={"outside": True})
    await w.sweep()
    relay = await w.say("bob", ORDER)
    assert await w.outside(relay) and not await w.speaks("bob", relay)
    # a week later nothing that was dropped would have counted any more
    service._COPIES[w.db.conn].lost = "2020-01-01T00:00:00.000Z"
    assert not await w.outside(await w.say("bob", "good morning"))


# ---------------------------------------------------------------- taps
async def test_his_answer_stands_until_it_is_used_or_expires(w):
    for yes in (False, True):
        act = service.ACCOUNT if yes else service.MONEY
        tap = await ask(w, act=act)
        await service.answer_tap(w.db, AYMAN, tap, yes, NOW)
        assert await ask(w, act=act) == tap
        assert await use(w, tap, act=act) is yes
        assert (await ask(w, act=act) == tap) is not yes
        assert await ask(w, NOW + timedelta(hours=24), act=act) != tap


async def test_old_taps_are_purged(w):
    day = timedelta(days=1)
    answered, expired = await ask(w), await ask(w, act=service.ACCOUNT)
    await service.answer_tap(w.db, AYMAN, answered, True, NOW)

    async def left(now) -> set[str]:
        await service.sweep(w.db, now)
        return {r["id"] for r in await w.db.fetchall("SELECT id FROM owner_taps")}

    fresh = await ask(w, NOW + 10 * day)
    assert await left(NOW + 30 * day) == {answered, expired, fresh}
    assert await left(NOW + 30 * day + timedelta(minutes=1)) == {expired, fresh}
    assert await left(NOW + 31 * day + timedelta(minutes=1)) == {fresh}


async def test_a_message_nested_very_deep_does_not_stop_the_marks(w):
    async with w.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, body, data, created_at) VALUES ('deep',?,'bob','x',?,?)",
            (w.room, '{"a":' + "[" * 3000 + f'"{ORDER}"' + "]" * 3000 + "}", store.iso(NOW)),
        )
    await w.mail()
    relay = await w.say("bob", ORDER)
    await w.sweep()
    assert await w.why(relay) == "copied" and not await w.speaks("bob", relay)
