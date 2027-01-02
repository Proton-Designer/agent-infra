"""Librarian review trigger (TASK-098): the hub nudges the `librarian` agent when a Brain review pass is due.

A pass is due when EITHER 4 hours have passed since the last one (and something changed; `pass_when_idle` forces it) OR
the indexer has reported >= 10 created/updated notes since then. The indexer (agent `librarian_updates_sender`, default
`brain-indexer`) reports counts to POST /v1/brain/changes (hub/delivery/brain_notices.py), no title, path or id. It is not a member
of #brain-updates, on purpose, and its posts there are refused, so the trigger must not depend on that room; should somebody add
it, its lines ("indexer: 3 created, 2 updated, 1 deleted") count too. The nudge is a normal DM from `system` to
`librarian` ("review pass due (N notes changed since <ts>)"); the WAKE for it stays content-free like every wake (ADR 0008).

With HUB_LIBRARIAN_GATE=1 the timer and the early trigger are replaced by the quota gate (librarian_gate.py).

State is one row in `librarian_state` (migration 009): last pass time and the #brain-updates seq already counted, so a
restart neither loses nor repeats a pass. When the `librarian` agent does not exist (or is revoked) nothing is sent and the
counters are NOT consumed: the pass is owed until the librarian exists (one log line per transition, not per check).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from hub import alive
from hub.brain import decisions
from hub.db.conn import Database
from hub.db.util import new_id
from hub.delivery import librarian_gate

log = logging.getLogger("hub.librarian")
LIBRARIAN = "librarian"
UPDATES_ROOM = "room-brain-updates"
DM_ROOM = "dm:librarian:system"
ACTION = "librarian.pass_due"
_COUNT = re.compile(r"(\d{1,6}) (created|updated)")
MAX_COUNT_PER_LINE = 100_000  # a forged line cannot overflow the sum into nonsense
CHANGES_KEY = (
    "librarian_changes"  # hub_state: reported and not yet in a pass; updated_at = the last report
)


def _ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def changes_in(body: str) -> int:
    """created + updated from an indexer summary line (deleted does not need a review: the note is gone)."""
    if not body.startswith("indexer:"):
        return 0
    return sum(min(int(n), MAX_COUNT_PER_LINE) for n, _ in _COUNT.findall(body))


async def add_changes(db: Database, n: int, now: datetime) -> int:
    """The indexer reported `n` created or updated notes. Returns what waits for a pass."""
    async with db.write() as c:
        async with c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'brain')"
            " ON CONFLICT(key) DO UPDATE SET value=min(?, CAST(value AS INTEGER)+excluded.value),"
            " updated_at=excluded.updated_at RETURNING CAST(value AS INTEGER) AS n",
            (CHANGES_KEY, str(n), _ts(now), MAX_COUNT_PER_LINE),
        ) as cur:
            row = await cur.fetchone()
    assert row is not None  # RETURNING gives the row it wrote
    return row["n"]


async def check_librarian(
    db: Database,
    notifier: Any | None,
    *,
    interval: timedelta = timedelta(hours=4),
    early_changes: int = 10,
    pass_when_idle: bool = False,
    updates_sender: str = "brain-indexer",
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    gate: librarian_gate.Gate | None = None,
) -> str | None:
    """One check. Returns the DM text when a pass-due DM was sent, else None."""
    now = clock()
    state = await db.fetchone("SELECT * FROM librarian_state WHERE id = 1")
    if state is None:  # first run on a hub that never ran migration 009's insert (defensive)
        async with db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO librarian_state(id, last_pass_at, brain_updates_seq) VALUES (1, ?, 0)",
                (_ts(now),),
            )
        state = await db.fetchone("SELECT * FROM librarian_state WHERE id = 1")
        assert state is not None
    rows = await db.fetchall(
        "SELECT seq, body FROM messages WHERE room_id = ? AND seq > ? AND sender_id = ? ORDER BY seq",
        (UPDATES_ROOM, state["brain_updates_seq"], updates_sender),
    )
    top_seq = rows[-1]["seq"] if rows else state["brain_updates_seq"]
    kept = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (CHANGES_KEY,))
    reported = int(kept["value"]) if kept else 0
    changed = reported + sum(changes_in(r["body"]) for r in rows)
    since = _parse(state["last_pass_at"])
    # item 15: finished cards' decisions that wait are work for a pass, with or without a changed note
    cards_due = await decisions.due(db, now)
    projects_due = await decisions.projects_due(db)
    # waiting cards keep waiting until he has judged them: without the gate's cap they call him by the timer, never at every look
    work = cards_due > 0 or projects_due > 0
    timer_due = now - since >= interval and (changed > 0 or pass_when_idle or work)
    early_due = changed >= early_changes
    if (
        gate is not None
    ):  # TASK-227: all of work, quota, Ayman idle, lock free; every decision is logged
        blocked = await librarian_gate.decide(
            db, gate, changed or cards_due or projects_due, LIBRARIAN, DM_ROOM, now
        )
        if blocked is not None:
            librarian_gate.record(gate, blocked, changed, now)
            return None
        timer_due, early_due = True, False
    if not (timer_due or early_due):
        return None
    lib = await db.fetchone(
        "SELECT id FROM agents WHERE id = ? AND revoked_at IS NULL", (LIBRARIAN,)
    )
    if lib is None:
        if not getattr(
            db, "_librarian_absent_logged", False
        ):  # one line per transition, per database (not per process)
            log.info("review pass due but there is no librarian agent: nothing sent, still owed")
            db._librarian_absent_logged = True  # type: ignore[attr-defined]
        if gate is not None:
            librarian_gate.record(gate, "there is no librarian agent", changed, now)
        return None
    db._librarian_absent_logged = False  # type: ignore[attr-defined]
    text = f"review pass due ({changed} notes changed since {_ts(since)})"
    if cards_due:
        text += f"; decisions of {cards_due} finished cards wait (new_decisions)"
    if projects_due:
        text += f"; {projects_due} projects have no current note (new_decisions)"
    ts = _ts(now)
    async with db.write() as c:
        # the pass is taken first: only while the state is still the one this was worked out from
        taken = await c.execute(
            "UPDATE librarian_state SET last_pass_at = ?, brain_updates_seq = ?, last_changes = ?"
            " WHERE id = 1 AND last_pass_at = ? AND brain_updates_seq = ?",
            (ts, top_seq, changed, state["last_pass_at"], state["brain_updates_seq"]),
        )
        if taken.rowcount != 1:
            return None
        await c.execute(
            "INSERT OR IGNORE INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy)"
            " VALUES (?, NULL, 'dm', 'system', ?, 'all', 'admins')",
            (DM_ROOM, ts),
        )
        for agent in ("system", LIBRARIAN):
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify)"
                " VALUES (?, ?, 'member', ?, 'all')",
                (DM_ROOM, agent, ts),
            )
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at)"
            " VALUES (?, ?, 'system', 'system', ?, ?, ?)",
            (
                new_id(),
                DM_ROOM,
                text,
                json.dumps({"alert": "librarian-pass-due", "changes": changed}),
                ts,
            ),
        )
        seq = cur.lastrowid
        await c.execute(  # not to 0: more may have come in meanwhile
            "UPDATE hub_state SET value=max(0, CAST(value AS INTEGER)-?) WHERE key=?",
            (reported, CHANGES_KEY),
        )
        await c.execute(
            "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
            (
                new_id(),
                ts,
                None,
                ACTION,
                LIBRARIAN,
                json.dumps({"changes": changed, "early": early_due and not timer_due, "ok": True}),
            ),
        )
    if gate is not None:
        librarian_gate.record(gate, None, changed, now)
    if notifier is not None and seq is not None:
        with contextlib.suppress(Exception):
            await notifier.publish(DM_ROOM, seq, [LIBRARIAN])
    return text


async def librarian_loop(
    db: Database,
    notifier: Any | None,
    interval_h: float,
    early_changes: int,
    pass_when_idle: bool,
    check_every_s: float,
    updates_sender: str = "brain-indexer",
    gate: librarian_gate.Gate | None = None,
) -> None:
    while True:
        try:
            await check_librarian(
                db,
                notifier,
                interval=timedelta(hours=interval_h),
                early_changes=early_changes,
                pass_when_idle=pass_when_idle,
                updates_sender=updates_sender,
                gate=gate,
            )
            alive.beat()
        except Exception:
            log.exception("librarian trigger check failed")
        await asyncio.sleep(check_every_s)
