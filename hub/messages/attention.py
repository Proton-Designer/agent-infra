"""TASK-244 (Comms v2 §7.5): one place decides whether something interrupts Ayman. Off unless HUB_ATTENTION=1; off = every path
behaves as before.

Every item has a CLASS given by the code path that raises it (a constant in the hub, never read from a message):
  interrupt                          a push
  decision, question                 a push with a deadline, or when it waits on him right now (a task in input_required, a
                                     permission prompt)
  anything else                      no push: it is in its room and in the digest
A push is further held back by, in this order: the same subject within 60 minutes (one push, the line counts repeats); quiet
hours (queued, then ONE push when they end; a question whose deadline falls inside them still pushes); and the daily budget
(then it is listed as held in the digest). The hub-down alarm (TASK-238) rings from outside the hub, in quiet hours too (a dead hub cannot dispatch); the hub records
it afterwards, and it counts against that day's budget.

The push itself is still the hub's one channel to him, his wake setting (the wake dispatcher). With none configured, items are
only recorded. No model, no content in any push."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
# `source` of the hub's own alarms (public exposure, a broken bridge, hub down): their own reserve. They ring always (deduped),
# in quiet hours too, and never use up or wait for the daily budget. No agent id can contain "@".
HUB = "@hub"
# only an interrupt of the hub's own is outside the day's budget: anything else it raises is counted like the rest
_BUDGETED = "(IFNULL(source, '') != '@hub' OR cls != 'interrupt')"
RELEASE_LABEL = "held overnight"

ON = False
BUDGET = 8
PER_SOURCE = 2  # pushes a day that any one agent can cause; the rest are held for the digest
QUIET = ("23:00", "07:00")
TZ = "America/Chicago"


def configure(on: bool, budget: int, quiet: str, tz: str, per_source: int = 2) -> None:
    global ON, BUDGET, QUIET, TZ, PER_SOURCE
    start, _, end = quiet.partition("-")
    for t in (start, end):  # a typo stops the start, loudly
        datetime.strptime(t, "%H:%M")
    ZoneInfo(tz)
    ON, BUDGET, QUIET, TZ, PER_SOURCE = on, budget, (start, end), tz, per_source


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
    c: Any,
    seq: int,
    cls: str,
    subject_key: str,
    deadline: str | None,
    at: str,
    *,
    ring: bool = False,
    pushed_at: str | None = None,
    source: str
    | None = None,  # the agent whose action raised it (None = the hub itself): its share of the day is limited
) -> None:
    """Inside the transaction that stores the message the item is about. The first class given to a message stands."""
    await c.execute(
        "INSERT OR IGNORE INTO attention_items(seq, cls, subject_key, deadline, created_at, ring, state, judged_at,"
        " pushed_at, source) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            seq,
            cls,
            subject_key[:200],
            deadline,
            at,
            int(ring),
            "pushed" if pushed_at else "new",
            pushed_at,
            pushed_at,
            source,
        ),
    )


async def allow(
    db: Database,
    seq: int,
    cls: str,
    subject_key: str,
    now: datetime | None = None,
    *,
    ring: bool = False,
    source: str | None = None,
) -> bool:
    """The wake dispatcher's one question before it rings Ayman for message `seq`. A message the hub did not class when it
    stored it gets `cls`, which the dispatcher chose from its own code path."""
    now = now or datetime.now(UTC)
    async with db.write() as c:
        await record(c, seq, cls, subject_key, None, _iso(now), ring=ring, source=source)
    return await judge(db, seq, now)


_HEARTBEAT = re.compile(r"^(\d{9,11}) (hub and brain|hub|brain)$")


async def collect(
    db: Database, notifier: Any, now: datetime | None = None, alerts: Path | None = None
) -> int:
    """Raise, once each, what no code path posts by itself: a permission prompt left waiting (232), a message unread at the
    end of the wake ladder (234), requests held for a usage window (237), and the hub-down alarm that rang him while the hub
    could not (238: `alerts` is the file heartbeat.sh writes; it already rang, so it is only recorded and counted)."""
    from hub.delivery import hook_presence, ladder, quota, unread
    from hub.messages import system_posts

    now = now or datetime.now(UTC)
    found: list[dict[str, Any]] = []
    for agent, since in await hook_presence.long_waits(db):
        found.append(
            dict(
                subject=f"permission:{agent}:{since}",
                cls=QUESTION,
                ring=True,  # it waits on him now
                source=agent,
                text=f"{await _name(db, agent)} waits on a permission prompt since {hook_presence.local_hhmm(since)}.",
                data={"alert": "permission_wait", "agent": agent},
            )
        )
    silent = await unread.outages(db)  # already told by the unread alarm: one alert per outage
    for s in await ladder.stuck(db):
        if silent.get(s["agent_id"], {}).get("alerted"):
            continue
        found.append(
            dict(
                subject=f"stuck:{s['agent_id']}:{s['sender_id']}:{s['since']}",
                cls=INTERRUPT,
                source=s["sender_id"] if s["sender_id"] not in ("system", "ayman") else None,
                text=f"{await _name(db, s['agent_id'])} has not read {s['n']} message(s) from "
                f"{await _name(db, s['sender_id'])}.",
                data={"alert": "ladder_stuck", "agent": s["agent_id"]},
            )
        )
    for h in await db.fetchall(
        "SELECT agent_id, release_at, COUNT(*) AS n FROM quota_holds WHERE released_at IS NULL"
        " GROUP BY agent_id, release_at"
    ):
        found.append(
            dict(
                subject=f"quota:{h['agent_id']}:{h['release_at']}",
                cls=REPORT,
                text=f"{await _name(db, h['agent_id'])} is near its usage limit: {h['n']} request(s) held until "
                f"{quota.hhmm(h['release_at'])}.",
                data={"alert": "quota_hold", "agent": h["agent_id"]},
            )
        )
    for line in (await asyncio.to_thread(_read, alerts))[-20:] if alerts else []:
        m = _HEARTBEAT.match(line)
        if m and now.timestamp() - int(m.group(1)) < 2 * 86400:
            rang = datetime.fromtimestamp(int(m.group(1)), UTC)
            found.append(
                dict(
                    subject=f"hubdown:{m.group(1)}",
                    cls=INTERRUPT,
                    source=HUB,
                    pushed_at=_iso(rang),
                    text=f"The {m.group(2)} on the Mac Mini was down at {rang.astimezone(ZoneInfo(TZ)):%H:%M} "
                    "(the heartbeat alarm rang you directly).",
                    data={"alert": "hub_down"},
                )
            )
    raised = 0
    for item in found:
        if await db.fetchone(
            "SELECT 1 FROM attention_items WHERE subject_key=?", (item["subject"][:200],)
        ):
            continue
        await system_posts.notify_owner(db, notifier, item.pop("text"), item.pop("data"), **item)
        raised += 1
    return raised


def _read(path: Path) -> list[str]:
    try:
        return path.expanduser().read_text().splitlines()
    except OSError:
        return []


async def _name(db: Database, agent_id: str) -> str:
    r = await db.fetchone("SELECT display_name FROM agents WHERE id=?", (agent_id,))
    return owner_label(agent_id, r["display_name"] if r else None)


async def loop(db: Database, notifier: Any, alerts: Path | None, every_s: float = 30.0) -> None:
    while True:
        try:
            await collect(db, notifier, alerts=alerts)
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("attention sweep failed")
        await asyncio.sleep(every_s)


async def pushes_today(db: Database, now: datetime | None = None) -> int:
    row = await db.fetchone(
        f"SELECT COUNT(DISTINCT pushed_at) AS n FROM attention_items WHERE pushed_at >= ? AND {_BUDGETED}",  # noqa: S608
        (_day_start(now or datetime.now(UTC)),),
    )
    return int(row["n"]) if row else 0


def _same_event(subject: str) -> tuple[str, list[str | int]]:
    """SQL over `subject_key`, and its arguments, for every item that is about the same event. A task that waits on him is raised
    twice: `needs-you:<task>` by the blocker and `input:<agent>:<task>` by the task's own state line."""
    head, _, task = subject.rpartition(":")
    if head == "needs-you":
        return "(subject_key=? OR (substr(subject_key,1,6)='input:' AND substr(subject_key,-?)=?))", [
            subject, len(task) + 1, f":{task}",
        ]  # fmt: skip
    if head.startswith("input:"):
        return "subject_key IN (?,?)", [subject, f"needs-you:{task}"]
    return "subject_key=?", [subject]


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
        if not (cls == INTERRUPT or (cls in (DECISION, QUESTION) and (deadline or item["ring"]))):
            await decided("digest")
            return False
        same, args = _same_event(item["subject_key"])
        async with c.execute(
            f"SELECT seq, subject_key FROM attention_items WHERE {same} AND seq != ?"  # noqa: S608 (fixed text)
            " AND state IN ('pushed','queued') AND judged_at > ? ORDER BY seq LIMIT 1",
            (*args, seq, _iso(now - timedelta(seconds=DEDUPE_S))),
        ) as cur:
            first = await cur.fetchone()
        if first is not None:
            await decided("repeat")
            # "again" is said of the same notice coming back, not of the other wording of one event
            if first["subject_key"] == item["subject_key"]:
                await _count_repeat(c, first["seq"])
            return False
        if item["source"] == HUB and cls == INTERRUPT:  # a real outage: rings in quiet hours too
            await decided("pushed", pushed_at=stamp)
            return True
        until = quiet_until(now)
        if until is not None and not (cls == QUESTION and deadline and _t(deadline) <= until):
            await decided("queued", due_at=_iso(until))
            return False
        if item["source"] not in (
            None,
            HUB,
        ):  # one agent cannot spend the day: its share, then the digest
            async with c.execute(
                "SELECT COUNT(DISTINCT pushed_at) AS n FROM attention_items WHERE source=? AND pushed_at >= ?",
                (item["source"], _day_start(now)),
            ) as cur:
                mine = await cur.fetchone()
            assert mine is not None  # an aggregate always returns a row
            if mine["n"] >= PER_SOURCE:
                await decided("held")
                return False
        async with c.execute(
            f"SELECT COUNT(DISTINCT pushed_at) AS n FROM attention_items WHERE pushed_at >= ? AND {_BUDGETED}",  # noqa: S608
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


async def put_off(db: Database, seqs: list[int], now: datetime) -> bool:
    """A push that was allowed but not sent yet is looked at again right before it goes. In quiet hours, unless it carries a
    hub alarm or a question whose deadline falls inside them, its items join the queue for the ONE push at their end (which
    asks the daily budget again). True = do not send now."""
    until = quiet_until(now)
    if until is None or not seqs:
        return until is not None
    marks = ",".join("?" * len(seqs))
    rows = await db.fetchall(
        f"SELECT seq, cls, deadline, source FROM attention_items WHERE state='pushed' AND seq IN ({marks})",  # noqa: S608
        tuple(seqs),
    )
    for r in rows:
        if (r["source"] == HUB and r["cls"] == INTERRUPT) or (
            r["cls"] == QUESTION and r["deadline"] and quiet_until(_t(r["deadline"])) == until
        ):
            return False
    async with db.write() as c:
        for r in rows:
            await c.execute(
                "UPDATE attention_items SET state='queued', pushed_at=NULL, judged_at=?, due_at=? WHERE seq=?",
                (_iso(now), _iso(until), r["seq"]),
            )
    return True


async def queued_due(db: Database, now: datetime) -> list[int]:
    """The messages the next `release` at `now` covers: its ring carries them, so one held up can queue them again."""
    rows = await db.fetchall(
        "SELECT seq FROM attention_items WHERE state='queued' AND due_at <= ? ORDER BY seq",
        (_iso(now),),
    )
    return [r["seq"] for r in rows]


async def release(db: Database, now: datetime | None = None) -> bool:
    """Quiet hours are over: everything queued becomes ONE push (or is listed as held when the budget is spent)."""
    now = now or datetime.now(UTC)
    stamp = _iso(now)
    if quiet_until(now) is not None:
        return False
    due = "SELECT 1 FROM attention_items WHERE state='queued' AND due_at <= ?"
    if await db.fetchone(due, (stamp,)) is None:
        return False
    from hub.delivery import reminders  # lazy: the delivery modules read this one

    async with (
        db.write() as c
    ):  # what waited for a card that needs nothing any more rings nobody: the digest has it
        await c.execute(
            "UPDATE attention_items SET state='digest', judged_at=? WHERE state='queued' AND due_at <= ?"
            f" AND (EXISTS (SELECT 1 FROM messages m WHERE m.seq=attention_items.seq AND {reminders.OUT_OF_DATE})"
            " OR EXISTS (SELECT 1 FROM tasks t WHERE subject_key LIKE 'input:%' AND t.message_id=substr(subject_key, -26)"
            f" AND NOT {reminders.CARD_ASKS}))",  # noqa: S608
            (stamp, stamp),
        )
    if await db.fetchone(due, (stamp,)) is None:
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
