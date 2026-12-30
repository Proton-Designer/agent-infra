"""What a category does when it applies to a sorted conversation (docs/board/SPEC.md: "categories with values and an effect"):
night = a push at once, also at night; now = a push, after the quiet hours; digest = a line of the next digest; board = nothing
more than its place on the board. Only while the sorter is on; the strongest effect counts, once.

The words are the sorter's own one line, never the message's. Where pushes carry no titles, not even the name of the category
leaves the Mini. Who writes to him can cause a push, so there are only so many a day: the rest are lines of the digest. The night ones are counted by themselves: what rings for less
cannot use them up."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta

import aiosqlite

from hub.items import plan, store
from hub.items.plan import Notice, clean
from hub.items.sender import Sender
from hub.items.store import iso
from hub.messages import attention
from hub.sorter.ports import Category, Sorted

STRENGTH = {"digest": 1, "now": 2, "night": 3}
MAX_A_DAY = 6  # pushes in 24 h: of the night ones, and of the others
BARE = "A message you want to hear about, on the hub"
PREFIX = "sorted|"


async def _on_the_board(c: aiosqlite.Connection, s: Sorted) -> bool:
    """The hub's own mail rules made an item of it, so they have told him already."""
    for _, outside_id in s.aliases:
        async with c.execute(
            "SELECT 1 FROM item_aliases WHERE source='gmail' AND outside_id=?", (outside_id,)
        ) as cur:
            if await cur.fetchone():
                return True
    return False


async def tell(
    c: aiosqlite.Connection,
    sender: Sender,
    s: Sorted,
    categories: Sequence[Category],
    now: datetime,
) -> None:
    """In the sorter's own write: told exactly when its result is stored."""
    hit = [k for k in categories if k.id in s.categories and k.effect in STRENGTH]
    if any(k.builtin for k in hit) and await _on_the_board(c, s):
        hit = [k for k in hit if not k.builtin]
    if not hit:
        return
    k = max(hit, key=lambda k: STRENGTH[k.effect])
    effect = k.effect
    if effect != "digest":
        async with c.execute(
            "SELECT COUNT(*) FROM item_outbox o JOIN item_aliases a ON a.item_id=o.item_id AND a.source='system'"
            " WHERE a.outside_id LIKE ? AND o.class='now' AND o.critical=? AND o.state != 'canceled' AND o.send_at > ?",
            (f"{PREFIX}%", int(effect == "night"), iso(now - timedelta(days=1))),
        ) as cur:
            row = await cur.fetchone()
        if row and row[0] >= MAX_A_DAY:
            effect = "digest"
    seen = store.Seen(kind="system", aliases=(("system", f"{PREFIX}{k.id}"),), seen_at=now)
    item_id = (await store.upsert(c, seen, now)).item_id
    assert item_id is not None  # the hub's own items are never purged
    at = now
    if effect == "digest":
        at = plan.next_digest(now, sender.cfg.tz)
    elif effect == "now":
        at = attention.quiet_until(now) or now
    slot = hashlib.sha256("|".join(s.aliases[0]).encode()).hexdigest()[:16]
    notice = Notice(
        "alarm", slot, f"{clean(k.name, 40)}: {s.summary}", "digest" if effect == "digest" else "now",
        effect == "night", at, at + plan.KEEP, bare=BARE,
    )  # fmt: skip
    await sender.put(c, item_id, notice, now)
