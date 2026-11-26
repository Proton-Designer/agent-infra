"""TASK-244 (Comms v2 §7.5): one place decides whether something interrupts Ayman. Off unless HUB_ATTENTION=1; off = every path
behaves as before.

Every item has a CLASS given by the code path that raises it (a constant in the hub, never read from a message):
  interrupt                          a push
  decision, question WITH a deadline a push
  anything else                      no push: it is in its room and in the digest
A push is further held back by, in this order: the same subject within 60 minutes (one push, the line counts repeats); quiet
hours (queued, then ONE push when they end; a question whose deadline falls inside them still pushes); and the daily budget
(then it is listed as held in the digest). The hub-down alarm (TASK-238) never passes through here: it runs outside the hub.

The push itself is still the hub's one channel to him, his wake setting (the wake dispatcher). With none configured, items are
only recorded. No model, no content in any push."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hub.agents.label import owner_label
from hub.db.conn import Database

log = logging.getLogger("hub.attention")

INTERRUPT, DECISION, QUESTION, REPORT, ACTIVITY = (
    "interrupt",
    "decision",
    "question",
    "report",
    "activity",
)
DEDUPE_S = 3600
RELEASE_LABEL = "held overnight"

ON = False
BUDGET = 8
QUIET = ("23:00", "07:00")
TZ = "America/Chicago"


def configure(on: bool, budget: int, quiet: str, tz: str) -> None:
    global ON, BUDGET, QUIET, TZ
    start, _, end = quiet.partition("-")
    for t in (start, end):  # a typo stops the start, loudly
        datetime.strptime(t, "%H:%M")
    ZoneInfo(tz)
    ON, BUDGET, QUIET, TZ = on, budget, (start, end), tz


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def quiet_until(now: datetime) -> datetime | None:
    """When the quiet hours we are in end, or None outside them."""
    start, end = QUIET
    if start == end:
        return None
    local = now.astimezone(ZoneInfo(TZ))
    at = local.strftime("%H:%M")
    inside = start <= at < end if start < end else (at >= start or at < end)
    if not inside:
        return None
    h, m = map(int, end.split(":"))
    over = local.replace(hour=h, minute=m, second=0, microsecond=0)
    return (over if over > local else over + timedelta(days=1)).astimezone(UTC)


def _day_start(now: datetime) -> str:
    local = now.astimezone(ZoneInfo(TZ))
    return _iso(local.replace(hour=0, minute=0, second=0, microsecond=0))


async def record(
    c: Any, seq: int, cls: str, subject_key: str, deadline: str | None, at: str
) -> None:
    """Inside the transaction that stores the message the item is about. The first class given to a message stands."""
    await c.execute(
        "INSERT OR IGNORE INTO attention_items(seq, cls, subject_key, deadline, created_at) VALUES (?,?,?,?,?)",
        (seq, cls, subject_key[:200], deadline, at),
    )


async def allow(
    db: Database, seq: int, cls: str, subject_key: str, now: datetime | None = None
) -> bool:
    """The wake dispatcher's one question before it rings Ayman for message `seq`. A message the hub did not class when it
    stored it gets `cls`, which the dispatcher chose from its own code path."""
    now = now or datetime.now(UTC)
    async with db.write() as c:
        await record(c, seq, cls, subject_key, None, _iso(now))
    return await judge(db, seq, now)


async def dispatch_owner(
    db: Database,
    notifier: Any,
    cls: str,
    subject_key: str,
    text: str,
    data: dict[str, Any],
    *,
    deadline: str | None = None,
) -> int | None:
    """Raise one thing for Ayman: the owner-only line, with the class of the code that raises it. The push is decided when
    the line wakes him."""
    from hub.messages import system_posts

    async with db.write() as c:
        seq = await system_posts.insert_owner(
            c, text, data, cls=cls, subject=subject_key, deadline=deadline
        )
    await system_posts.published(notifier, system_posts.OWNER_ROOM, seq)
    return seq


async def collect(db: Database, notifier: Any, now: datetime | None = None) -> int:
    """The two things that only showed on Home before: a permission prompt left waiting (TASK-232) and a message nobody has
    read at the end of the wake ladder (TASK-234). Each is raised once."""
    from hub.delivery import hook_presence, ladder

    found: list[tuple[str, str, dict[str, Any]]] = []
    for agent, since in await hook_presence.long_waits(db):
        found.append(
            (
                f"permission:{agent}:{since}",
                f"{await _name(db, agent)} waits on a permission prompt since {hook_presence.local_hhmm(since)}.",
                {"alert": "permission_wait", "agent": agent},
            )
        )
    for s in await ladder.stuck(db):
        found.append(
            (
                f"stuck:{s['agent_id']}:{s['sender_id']}:{s['since']}",
                f"{await _name(db, s['agent_id'])} has not read {s['n']} message(s) from "
                f"{await _name(db, s['sender_id'])}.",
                {"alert": "ladder_stuck", "agent": s["agent_id"]},
            )
        )
    raised = 0
    for subject, text, data in found:
        if (
            await db.fetchone("SELECT 1 FROM attention_items WHERE subject_key=?", (subject[:200],))
            is None
        ):
            await dispatch_owner(db, notifier, INTERRUPT, subject, text, data)
            raised += 1
    return raised


async def _name(db: Database, agent_id: str) -> str:
    r = await db.fetchone("SELECT display_name FROM agents WHERE id=?", (agent_id,))
    return owner_label(agent_id, r["display_name"] if r else None)


async def loop(db: Database, notifier: Any, every_s: float = 30.0) -> None:
    while True:
        try:
            await collect(db, notifier)
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("attention sweep failed")
        await asyncio.sleep(every_s)


async def pushes_today(db: Database, now: datetime | None = None) -> int:
    row = await db.fetchone(
        "SELECT COUNT(DISTINCT pushed_at) AS n FROM attention_items WHERE pushed_at >= ?",
        (_day_start(now or datetime.now(UTC)),),
    )
    return int(row["n"]) if row else 0


async def judge(db: Database, seq: int, now: datetime | None = None) -> bool:
    """Push now for the item of message `seq`? Decided once; asked again it is always no."""
    now = now or datetime.now(UTC)
    stamp = _iso(now)
    async with db.write() as c:
        async with c.execute(
            "SELECT * FROM attention_items WHERE seq=? AND state='new'", (seq,)
        ) as cur:
            item = await cur.fetchone()
        if item is None:
            return False

        async def decided(state: str, **more: str) -> None:
            cols = "".join(f", {k}=?" for k in more)  # fixed column names from this module
            await c.execute(
                f"UPDATE attention_items SET state=?, judged_at=?{cols} WHERE seq=?",  # noqa: S608
                (state, stamp, *more.values(), seq),
            )

        cls, deadline = item["cls"], item["deadline"]
        if not (cls == INTERRUPT or (cls in (DECISION, QUESTION) and deadline)):
            await decided("digest")
            return False
        async with c.execute(
            "SELECT seq FROM attention_items WHERE subject_key=? AND seq != ? AND state IN ('pushed','queued')"
            " AND judged_at > ? ORDER BY seq LIMIT 1",
            (item["subject_key"], seq, _iso(now - timedelta(seconds=DEDUPE_S))),
        ) as cur:
            first = await cur.fetchone()
        if first is not None:
            await decided("repeat")
            await _count_repeat(c, first["seq"])
            return False
        until = quiet_until(now)
        if until is not None and not (cls == QUESTION and deadline and _t(deadline) <= until):
            await decided("queued", due_at=_iso(until))
            return False
        async with c.execute(
            "SELECT COUNT(DISTINCT pushed_at) AS n FROM attention_items WHERE pushed_at >= ?",
            (_day_start(now),),
        ) as cur:
            counted = await cur.fetchone()
        assert counted is not None  # an aggregate always returns a row
        if counted["n"] >= BUDGET:
            await decided("held")
            return False
        await decided("pushed", pushed_at=stamp)
        return True


async def _count_repeat(c: Any, seq: int) -> None:
    """The counter on the line. Only on the hub's own lines: nobody else's words are ever changed."""
    await c.execute("UPDATE attention_items SET repeats = repeats + 1 WHERE seq=?", (seq,))
    async with c.execute("SELECT repeats FROM attention_items WHERE seq=?", (seq,)) as cur:
        got = await cur.fetchone()
    assert got is not None  # updated just above
    n = got["repeats"]
    async with c.execute(
        "SELECT body FROM messages WHERE seq=? AND sender_id='system'", (seq,)
    ) as cur:
        row = await cur.fetchone()
    if row is not None:
        base = row["body"].split("\n(again ")[0]
        await c.execute(
            "UPDATE messages SET body=? WHERE seq=?", (f"{base}\n(again {n} more time(s))", seq)
        )


async def release(db: Database, now: datetime | None = None) -> bool:
    """Quiet hours are over: everything queued becomes ONE push (or is listed as held when the budget is spent)."""
    now = now or datetime.now(UTC)
    stamp = _iso(now)
    if quiet_until(now) is not None:
        return False
    waiting = await db.fetchone(
        "SELECT 1 FROM attention_items WHERE state='queued' AND due_at <= ?", (stamp,)
    )
    if waiting is None:
        return False
    spent = await pushes_today(db, now) >= BUDGET
    async with db.write() as c:
        await c.execute(
            "UPDATE attention_items SET state=?, pushed_at=?, judged_at=? WHERE state='queued' AND due_at <= ?",
            ("held" if spent else "pushed", None if spent else stamp, stamp, stamp),
        )
    return not spent


async def held_today(db: Database, now: datetime | None = None) -> int:
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM attention_items WHERE state='held' AND judged_at >= ?",
        (_day_start(now or datetime.now(UTC)),),
    )
    return int(row["n"]) if row else 0


async def status(db: Database, now: datetime | None = None) -> dict[str, Any]:
    """Counts only, for Home."""
    now = now or datetime.now(UTC)
    return {
        "pushes": await pushes_today(db, now),
        "budget": BUDGET,
        "quiet": quiet_until(now) is not None,
        "held": await held_today(db, now),
    }
