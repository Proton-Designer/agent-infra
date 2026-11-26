# ruff: noqa: F811
"""TASK-244: one dispatcher decides what interrupts Ayman: class from the code path, budget, quiet hours, dedupe."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from hub.delivery import digest, hook_presence
from hub.delivery.wake import WakeDispatcher
from hub.messages import attention, system_posts
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.delivery.test_wake import POLICY, public_dns

pytestmark = pytest.mark.asyncio
HUB = Path(__file__).resolve().parents[2] / "hub"
NOON = datetime(2026, 11, 26, 18, 0, tzinfo=UTC)  # 12:00 in Chicago
NIGHT = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)  # 02:00 in Chicago
MORNING = datetime(2026, 11, 26, 13, 1, tzinfo=UTC)  # 07:01


@pytest.fixture
def on(hub, monkeypatch):
    attention.configure(True, 8, "23:00-07:00", "America/Chicago")
    yield hub
    attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def item(hub, cls, subject, now=NOON, deadline=None, text="a line") -> bool:
    async with hub.db.write() as c:
        seq = await system_posts.insert_owner(
            c,
            text,
            {"alert": "x"},
            cls=cls,
            subject=subject,
            deadline=deadline,
            at=attention._iso(now),
        )
    assert seq is not None
    return await attention.judge(hub.db, seq, now)


async def states(hub) -> list[str]:
    return [
        r["state"] for r in await hub.db.fetchall("SELECT state FROM attention_items ORDER BY seq")
    ]


async def test_class_and_deadline_decide_whether_it_may_push(on):
    assert await item(on, attention.INTERRUPT, "a")
    assert await item(on, attention.DECISION, "b", deadline="2026-11-27T00:00:00.000Z")
    for cls, subject in (
        (attention.DECISION, "c"),
        (attention.QUESTION, "d"),
        (attention.REPORT, "e"),
        (attention.ACTIVITY, "f"),
    ):
        assert not await item(on, cls, subject), cls
    assert await states(on) == ["pushed", "pushed", "digest", "digest", "digest", "digest"]


async def test_the_ninth_interrupt_of_the_day_is_held_for_the_digest(on):
    got = [
        await item(on, attention.INTERRUPT, f"s{n}", NOON + timedelta(minutes=n)) for n in range(9)
    ]
    assert got == [True] * 8 + [False]
    assert await attention.status(on.db, NOON + timedelta(minutes=10)) == {
        "pushes": 8,
        "budget": 8,
        "quiet": False,
        "held": 1,
    }
    text = (await digest.build(on.db, at=NOON + timedelta(minutes=10)))["text"]
    assert text.endswith("1 more held (over today's push budget).")
    assert await item(on, attention.INTERRUPT, "tomorrow", NOON + timedelta(days=1))


async def test_the_same_subject_within_an_hour_pushes_once_and_the_line_counts(on):
    assert await item(on, attention.INTERRUPT, "same", text="eng2 is stuck")
    for minutes in (5, 50):
        assert not await item(on, attention.INTERRUPT, "same", NOON + timedelta(minutes=minutes))
    first = await on.db.fetchone(
        "SELECT body FROM messages WHERE room_id=? ORDER BY seq LIMIT 1", (system_posts.OWNER_ROOM,)
    )
    assert first["body"] == "eng2 is stuck\n(again 2 more time(s))"
    assert await item(on, attention.INTERRUPT, "same", NOON + timedelta(minutes=70))


async def test_quiet_hours_queue_for_seven_and_a_question_due_before_then_still_pushes(on):
    assert not await item(on, attention.INTERRUPT, "night-1", NIGHT)
    assert not await item(on, attention.INTERRUPT, "night-2", NIGHT)
    assert await item(
        on, attention.QUESTION, "due-soon", NIGHT, deadline="2026-11-26T10:00:00.000Z"
    )  # 04:00
    assert not await item(
        on, attention.QUESTION, "due-later", NIGHT, deadline="2026-11-26T20:00:00.000Z"
    )
    assert await attention.release(on.db, NIGHT) is False
    assert await attention.release(on.db, MORNING) is True
    assert await attention.release(on.db, MORNING) is False  # once
    assert await states(on) == ["pushed"] * 4
    assert (
        await attention.pushes_today(on.db, MORNING) == 2
    )  # the night one, and ONE for everything that waited


async def test_the_wake_dispatcher_rings_him_only_when_the_dispatcher_says_so(on):
    posts = []

    def handler(req):
        posts.append(req)
        return httpx.Response(200)

    wake = {
        "type": "ntfy",
        "min_interval_s": 0,
        "target": {"url": "https://ntfy.example.com/hub-ayman"},
    }
    async with on.db.write() as c:
        await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
    d = WakeDispatcher(
        on.db, on.app.state.notifier, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=lambda: NOON, default_tz="UTC", policy=POLICY, resolver=public_dns,
    )  # fmt: skip
    await on.make("w1")
    room = "dm:ayman:w1"
    async with on.db.write() as c:
        await c.execute("INSERT INTO rooms(id, kind, created_at) VALUES (?, 'dm', 'x')", (room,))
        for a in ("ayman", "w1"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, joined_at, notify) VALUES (?,?,'x','all')",
                (room, a),
            )
    # an agent's own message, whatever it claims about itself: never a push
    _, seq = await add_message(on, "w1", room=room, body="URGENT")
    async with on.db.write() as c:
        await c.execute(
            "UPDATE messages SET data=? WHERE seq=?",
            ('{"cls":"interrupt","class":"interrupt","urgent":true}', seq),
        )
    await d.on_message(seq)
    assert posts == [] and await states(on) == ["digest"]
    async with on.db.write() as c:
        seq = await system_posts.insert_owner(
            c, "needs you", {"alert": "x"}, cls=attention.INTERRUPT, subject="s"
        )
    assert seq is not None
    await d.on_message(seq)
    assert len(posts) == 1 and "needs you" not in posts[0].content.decode()


async def test_a_waiting_permission_prompt_is_raised_once_naming_the_verified_id(on):
    await on.make("w1")
    async with on.db.write() as c:
        await c.execute("UPDATE agents SET display_name='Jarvis' WHERE id='w1'")
    await hook_presence.record(on.db, "w1", "blocked_permission")
    async with on.db.write() as c:
        await c.execute("UPDATE agent_beacons SET since='2000-01-01T00:00:00.000Z'")
    assert await attention.collect(on.db, None) == 1
    assert await attention.collect(on.db, None) == 0
    row = await on.db.fetchone(
        "SELECT m.body, i.cls FROM attention_items i JOIN messages m ON m.seq=i.seq"
    )
    assert (
        row["body"].startswith("Jarvis (w1) waits on a permission prompt since ")
        and row["cls"] == "interrupt"
    )


async def test_with_the_flag_off_nothing_is_recorded(hub):
    assert attention.ON is False
    async with hub.db.write() as c:
        await system_posts.insert_owner(c, "x", {"alert": "x"}, cls=attention.INTERRUPT)
        await system_posts.insert_shared(c, "public_exposure_failed")
    assert await hub.db.fetchone("SELECT 1 FROM attention_items") is None


def test_every_ring_of_the_owner_goes_through_the_dispatcher():
    """A new `_note` call is a new way to interrupt him: it must be gated, then counted here."""
    src = (HUB / "delivery" / "wake.py").read_text()
    calls = [i for i in range(len(src)) if src.startswith("await self._note(", i)]
    assert len(calls) == 3, "a new ring path: gate it with _owner_may (or the release) and count it"
    on_message, owner_watch, release = calls
    assert "_owner_may(seq, row)" in src[on_message - 250 : on_message]
    assert "_owner_may(seq, row)" in src[owner_watch - 150 : owner_watch]
    assert "attention.release(" in src[release - 600 : release]
    others = [
        p.name
        for p in HUB.rglob("*.py")
        if p.name != "wake.py"
        and "_note(" in p.read_text()
        and "wake" in p.read_text().lower()
        and "self._note(OWNER" in p.read_text()
    ]
    assert others == []
