"""hub/sources/queue.py: what the sorter takes and gives back."""

from __future__ import annotations

from datetime import timedelta

from hub.sources import queue
from hub.sources.base import Pointer
from tests.items.conftest import local
from tests.sources.conftest import MIN, Town

QUIET, LONGEST = 3 * MIN, 30 * MIN


def ptr(n: str, thread: str, at_minute: int, source: str = "gmail-personal") -> Pointer:
    return Pointer(source, n, thread, local(10, at_minute))


async def put(town: Town, *pointers: Pointer) -> list[bool]:
    async with town.db.write() as c:
        return [await queue.put(c, p, p.arrived_at) for p in pointers]


async def take(town: Town, minute: int, limit: int = 10, batch: str = "b1") -> list[str]:
    async with town.db.write() as c:
        got = await queue.take(c, local(10, minute), QUIET, LONGEST, limit, batch)
    return [p.outside_id for p in got]


async def test_a_pointer_is_queued_once_also_when_it_is_done(connected: Town):
    assert await put(connected, ptr("a", "t", 1), ptr("a", "t", 1)) == [True, False]
    await take(connected, 10)
    async with connected.db.write() as c:
        assert await queue.done(c, "b1") == 1
    assert await put(connected, ptr("a", "t", 1)) == [False]
    assert await take(connected, 20, batch="b2") == []


async def test_whole_conversations_once_quiet_oldest_first(connected: Town):
    await put(connected, ptr("a1", "a", 1), ptr("b1", "b", 2), ptr("a2", "a", 3), ptr("c1", "c", 9))
    assert await take(connected, 4) == []  # neither has been quiet for 3 minutes
    assert await take(connected, 7, limit=2) == ["a1", "a2"]  # b would be a third
    assert await take(connected, 7, batch="b2") == ["b1"]  # c is not quiet yet, a is taken
    assert await take(connected, 13, batch="b3") == ["c1"]


async def test_one_conversation_longer_than_the_limit_is_taken_whole(connected: Town):
    await put(connected, *[ptr(f"a{i}", "a", i) for i in range(1, 6)])
    assert len(await take(connected, 20, limit=2)) == 5


async def test_a_busy_conversation_goes_after_the_longest_wait(connected: Town):
    await put(connected, *[ptr(f"a{i}", "a", i) for i in range(0, 31, 2)])
    assert await take(connected, 29) == []
    assert len(await take(connected, 31)) == 16


async def test_given_back_it_waits_and_dropped_it_never_comes(connected: Town):
    await put(connected, ptr("a1", "a", 1), ptr("a2", "a", 2))
    await take(connected, 10)
    async with connected.db.write() as c:
        assert await queue.drop(c, [ptr("a2", "a", 2)], "deleted") == 1
        assert await queue.give_back(c, "b1", local(10, 20), "limit") == 1
        assert await queue.oldest_waiting(c) == local(10, 1)
    assert await take(connected, 15, batch="b2") == []
    await put(connected, ptr("a3", "a", 12))
    assert await take(connected, 16, batch="b2") == []  # nothing of a held conversation
    assert await take(connected, 20, batch="b2") == ["a1", "a3"]
    rows = {r["outside_id"]: r for r in await connected.queue()}
    assert rows["a1"]["attempts"] == 1 and rows["a2"]["state"] == "dropped"
    async with connected.db.write() as c:
        await queue.done(c, "b2")
        assert await queue.oldest_waiting(c) is None
        assert await queue.purge(c, local(10, 5)) == 2  # a1 and a2; a3 is younger
        assert await queue.purge(c, local(10, 5) + timedelta(days=1)) == 1


async def test_nothing_of_a_source_that_is_off_is_taken(connected: Town):
    await put(connected, ptr("a", "t", 1), ptr("b", "u", 1, "drive"))
    await connected.disconnect("gmail-personal")
    assert await take(connected, 20) == ["b"]
