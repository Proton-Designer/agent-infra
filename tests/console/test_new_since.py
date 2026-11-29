"""NEW-SINCE: the Tasks pipeline says what is new since the owner's visit before this one."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.console import loose
from tests.console.test_loose_tasks import frag
from tests.console.test_task_stacks import review_column, seed

pytestmark = pytest.mark.asyncio


async def baseline(hub) -> str:
    return await loose.new_since(hub.db, "ayman")


async def test_stacks_and_cards_say_what_is_new_since_the_visit_before(hub):
    c, t = await seed(hub)  # real1's a, b, c are 1 to 3 minutes old, solo is now
    assert (await c.get("/dashboard/work")).status_code == 200
    assert "lflag new" not in await frag(c)  # the first visit marks nothing
    async with (
        hub.db.write() as db
    ):  # as if that visit was 150 seconds ago... and long enough to be another one
        await db.execute(
            "UPDATE page_visits SET seen_at=?",
            (loose._stamp(datetime.now(UTC) - timedelta(minutes=2, seconds=30)),),
        )  # noqa: SLF001
    gap, loose.VISIT_GAP_S = loose.VISIT_GAP_S, 60
    try:
        await c.get("/dashboard/work")
    finally:
        loose.VISIT_GAP_S = gap
    col = review_column(await frag(c))
    face = col[col.index("<summary ") : col.index("</summary>")]
    assert '<span class="lflag new">2 new</span>' in face and ", 2 new" in face  # a and b, not c
    assert (
        col.count('<span class="lflag new">new</span>') == 3
    )  # a, b inside the stack, and the lone card
    kept = await baseline(hub)
    await c.get(
        "/dashboard/work"
    )  # a reload soon after, and a live refresh, keep the starting point
    await frag(c)
    assert await baseline(hub) == kept != ""


async def test_a_visit_after_a_gap_starts_from_the_load_before_it(hub):
    start = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
    for minutes in (0, 5, 8, 60):
        await loose.visit(hub.db, "ayman", start + timedelta(minutes=minutes))
        got = await baseline(hub)
        assert got == (loose._stamp(start + timedelta(minutes=8)) if minutes == 60 else "")  # noqa: SLF001
    await loose.visit(hub.db, "ayman", start + timedelta(minutes=65))
    assert await baseline(hub) == loose._stamp(start + timedelta(minutes=8))  # noqa: SLF001
