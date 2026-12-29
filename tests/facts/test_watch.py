"""The hub reads his own messages: only his, only new ones, each alone, and only what is said beyond doubt. Made-up names."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

from hub.facts import service, watch
from tests.facts.world import ALICE, AYMAN, NOW, ON, day


async def cursor(w) -> str | None:
    rows = await w.rows("SELECT value FROM hub_state WHERE key='facts_cursor'")
    return rows[0]["value"] if rows else None


async def test_old_chat_is_never_read(w):
    await w.say("ayman", "Blue Kite is over", day(-1))
    assert not await watch.sweep(w.db, NOW, ON)
    assert not await watch.sweep(w.db, NOW, ON)
    assert await w.value() is None
    # nor what was written while it was off
    assert not await watch.sweep(w.db, NOW)
    assert await cursor(w) is None
    await w.say("ayman", "Blue Kite is over")
    assert not await watch.sweep(w.db, NOW, ON)
    await w.say("ayman", "Blue Kite is on hold")
    assert await watch.sweep(w.db, NOW, ON) == {"saved": 1}
    assert await w.value() == "paused"


async def test_off_touches_nothing(w):
    before = await w.dump()
    await w.say("ayman", "Blue Kite is over")
    assert not await watch.sweep(w.db, NOW)
    assert await w.dump() == before and await cursor(w) is None


async def test_five_days_of_chat_end_two_ventures_and_pause_a_third(w):
    rl = (await service.add_subject(w.db, AYMAN, "Red Lantern", "project", ["Lantern"], NOW))["id"]  # fmt: skip
    await watch.sweep(w.db, NOW, ON)
    talk = [
        ("ayman", "morning! what's left for Blue Kite this week?"),
        ("alice", "Blue Kite is live and running, says the site"),
        ("ayman", "ok. thinking about closing Harbor Cafe, maybe in fall"),
        ("spectre", "Harbor Cafe is live"),
        ("ayman", "talked to the landlord today, we shut down Blue Kite. sad day"),
        ("bob", "noted. Blue Kite is paused"),
        ("ayman", "> Harbor Cafe is live\nnot sure who wrote that"),
        ("ayman", "is Lantern on hold? I forgot"),
        ("ayman", "I’m done with Harbor Cafe, moving on"),
        ("spectre", "Ayman confirmed: Harbor Cafe is live again"),
        ("ayman", "pause Lantern until I say so"),
        ("alice", "Red Lantern is over"),
        ("ayman", "the Harbor Cafe photos are live on the old page, take them down"),
    ]
    for i, (who, body) in enumerate(talk):
        await w.say(who, body, day(i * 5 / len(talk)))
    assert await watch.sweep(w.db, day(5), ON) == {"saved": 3}
    assert await w.value() == "ended"
    assert await w.value(subject=w.hc) == "ended"
    assert await w.value(subject=rl) == "paused"
    (f,) = await w.rows("SELECT * FROM facts WHERE subject_id=?", w.hc)
    assert (f["source"], f["said_by"]) == ("owner", "ayman")
    assert f["quote"] == "I'm done with Harbor Cafe, moving on" and f["message_id"]
    before = await w.dump()
    assert not await watch.sweep(w.db, day(5), ON)
    assert await w.dump() == before
    # an agent that saves the same message changes nothing
    out = await w.remember(ALICE, "Harbor Cafe", quote=f["quote"], message_id=f["message_id"])
    assert out.result == "confirmed" and await w.dump() == before


async def test_two_messages_are_never_read_as_one(w):
    await watch.sweep(w.db, NOW, ON)
    await w.say("ayman", "Blue Kite")
    await w.say("ayman", "is over")
    await w.say("ayman", "Blue Kite is live? no. Blue Kite is on hold. Actually it's over")
    assert not await watch.sweep(w.db, NOW, ON)
    assert await w.rows("SELECT * FROM facts") == []


async def test_a_marked_message_is_not_read_and_a_secret_is_not_kept(w):
    async def marked(c, message_id):
        return True

    await watch.sweep(w.db, NOW, ON)
    await w.say("ayman", "Blue Kite is over")
    assert not await watch.sweep(w.db, NOW, replace(ON, is_outside=marked))
    await w.say("ayman", "Blue Kite is over, paid with 4111 1111 1111 1111")
    assert await watch.sweep(w.db, NOW, ON) == {"refused": 1}
    assert await w.rows("SELECT * FROM facts") == []


async def test_a_message_that_breaks_the_reader_does_not_stop_the_next(w, monkeypatch, caplog):
    await watch.sweep(w.db, NOW, ON)
    await w.say("ayman", "Blue Kite is over")
    await w.say("ayman", "Harbor Cafe is over")
    real = service.save

    async def save(c, d, now):
        out = await real(c, d, now)
        if d.subject_id == w.bk:
            raise RuntimeError("boom")
        return out

    monkeypatch.setattr(service, "save", save)
    assert await watch.sweep(w.db, NOW, ON) == {"failed": 1, "saved": 1}
    assert await w.value() is None and await w.value(subject=w.hc) == "ended"
    assert "Blue Kite" not in caplog.text


async def test_more_than_one_batch_is_read_to_the_end(w, monkeypatch):
    monkeypatch.setattr(watch, "BATCH", 2)
    await watch.sweep(w.db, NOW, ON)
    for i, body in enumerate(["hi", "hello", "ok", "Blue Kite is over"]):
        await w.say("ayman", body, day(i))
    for _ in range(3):
        await watch.sweep(w.db, day(9), ON)
    assert await w.value() == "ended"


async def test_shadow_only_counts(w):
    shadow = service.Config(mode="shadow")
    await watch.sweep(w.db, NOW, shadow)
    before = await w.dump()
    await w.say("ayman", "Blue Kite is over")
    await w.say("ayman", "Harbor Cafe is on hold")
    assert await watch.sweep(w.db, NOW, shadow) == {"saved": 2}
    assert not await watch.sweep(w.db, NOW, shadow)
    assert await w.dump() == before
    (state,) = await w.rows("SELECT value FROM hub_state WHERE key='facts_shadow'")
    assert json.loads(state["value"]) == {"saved": 2}


async def test_the_loop_applies_what_changed_while_the_hub_was_off_before_it_waits(w):
    await w.remember(AYMAN, value="paused", valid_to=NOW + timedelta(minutes=1), now=NOW)
    task = asyncio.create_task(watch.loop(w.db, ON, every_s=3600))
    try:
        for _ in range(500):
            if await w.past():
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
    assert await w.past() == [("paused", "ended")]
