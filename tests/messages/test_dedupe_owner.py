"""DEDUPE-OWNER-ALERTS: one event, one push to Ayman. Replays the two duplicate shapes of the P0 baseline (35 silent-machine
pairs, 6 needs-you/input pairs) and checks that distinct events still push once each."""

from datetime import timedelta

from hub.machines import vitals
from hub.messages import attention, system_posts
from tests.delivery.conftest import hub  # noqa: F401  (the fixture `on` builds on)
from tests.messages.test_attention import NOON, item, on, states  # noqa: F401  (fixture)

__all__ = ["on"]


async def pushed(h) -> list[str]:
    rows = await h.db.fetchall(
        "SELECT subject_key FROM attention_items WHERE state='pushed' ORDER BY seq"
    )
    return [r["subject_key"] for r in rows]


async def judge_new(h, now) -> None:
    """What the wake dispatcher asks for each new message, in the order they were stored."""
    for r in await h.db.fetchall("SELECT seq FROM attention_items WHERE state='new' ORDER BY seq"):
        await attention.judge(h.db, r["seq"], now)


async def test_35_silent_machine_events_push_35_times_not_70(on):  # noqa: F811
    for n in range(35):
        at = NOON + timedelta(days=n)
        await vitals._tell(on.db, None, "macbook", "machine_silent", "MacBook is silent.")
        async with on.db.write() as c:  # _tell stamps the wall clock: put this round on its own day
            await c.execute(
                "UPDATE attention_items SET created_at=? WHERE state='new'", (attention._iso(at),)
            )
        await judge_new(on, at)
        await vitals._tell(on.db, None, "macbook", "machine_recovered", "MacBook is back.")
        await judge_new(on, at + timedelta(minutes=5))
    got = await pushed(on)
    assert got == ["machine:macbook"] * 35
    owner = await on.db.fetchall(
        "SELECT body FROM messages WHERE room_id=? AND kind='system'", (system_posts.OWNER_ROOM,)
    )
    assert not any(
        "(again" in r["body"] for r in owner
    )  # the #ops twin is not a repeat of his line
    ops = await on.db.fetchall("SELECT 1 FROM messages WHERE room_id=?", (system_posts.OPS_ROOM,))
    assert len(ops) == 70  # both lines are still written


async def test_6_blocked_tasks_push_once_each_whichever_wording_comes_first(on):  # noqa: F811
    for n in range(6):
        at = NOON + timedelta(days=n)
        pair = [
            (attention.INTERRUPT, f"needs-you:T{n}"),
            (attention.QUESTION, f"input:eng2:T{n}"),
        ]
        first, second = pair if n % 2 else pair[::-1]
        for cls, subject in (first, second):
            async with on.db.write() as c:
                seq = await system_posts.dispatch_owner(
                    c, "a line", {"alert": "x"}, cls=cls, subject=subject, at=attention._iso(at)
                )
                await c.execute("UPDATE attention_items SET ring=1 WHERE seq=?", (seq,))
            await judge_new(on, at + timedelta(seconds=30))
    assert len(await pushed(on)) == 6 and (await states(on)).count("repeat") == 6


async def test_distinct_events_still_push_once_each(on):  # noqa: F811
    for subject in (
        "needs-you:A",
        "needs-you:B",
        "input:eng2:C",
        "machine:mini",
        "machine:macbook",
    ):
        assert await item(on, attention.INTERRUPT, subject), subject
    assert await item(
        on, attention.INTERRUPT, "needs-you:XA"
    )  # "A" is not the tail of another task
    for down in (["hub"], ["brain"]):  # a second service on the same machine is a second event
        await vitals._tell(on.db, None, "mini", "service_down", "down", down)
    await judge_new(on, NOON + timedelta(minutes=1))
    got = await pushed(on)
    assert got.count("service:mini:hub") == 1 and got.count("service:mini:brain") == 1


async def test_only_an_interrupt_of_the_hubs_own_skips_quiet_hours_and_the_budget(on):  # noqa: F811
    night = NOON.replace(hour=8)  # 02:00 in Chicago
    for cls, subject in ((attention.INTERRUPT, "outage"), (attention.QUESTION, "asking")):
        async with on.db.write() as c:
            await system_posts.dispatch_owner(
                c, "a line", {"alert": "x"}, cls=cls, subject=subject, ring=True,
                source=attention.HUB, at=attention._iso(night),
            )  # fmt: skip
    await judge_new(on, night)
    assert await states(on) == ["pushed", "queued"]
    day = NOON + timedelta(days=2)
    for n in range(8):
        assert await item(on, attention.INTERRUPT, f"spent{n}", day + timedelta(minutes=n))
    async with on.db.write() as c:
        seq = await system_posts.dispatch_owner(
            c, "a line", {"alert": "x"}, cls=attention.QUESTION, subject="late", ring=True,
            source=attention.HUB, at=attention._iso(day),
        )  # fmt: skip
    assert seq is not None and not await attention.judge(on.db, seq, day + timedelta(minutes=20))
    assert (await states(on))[-1] == "held"
