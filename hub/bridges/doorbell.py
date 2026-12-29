"""Shared doorbell logic for the bridges that ring Spectre (email, Slack). ADR 0008.

A doorbell rings when the bridged agent has a DM / mention / notify=all message it is not
listening for. This module holds the part both bridges share: deciding that a message qualifies
(`_triage`), coalescing (`_accumulate`: ONE ring per min-interval), the global-pause and quiet-hours
hold (`_gate`), and the tap loop that feeds new message seqs (`_pump`). What a bridge SENDS and its
own caps live in the subclass."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from hub import alive
from hub.db.conn import Database
from hub.delivery import addressed, notices, received
from hub.delivery.wake import quiet_state
from hub.limits import Limits
from hub.messages import forward
from hub.rules import service as rules

log = logging.getLogger("hub.bridge.doorbell")


@dataclass
class _Pending:
    count: int = 0
    last_message_id: str = ""
    last_sender: str = ""
    last_room_id: str = ""
    last_label: str = ""
    due: float = 0.0
    rooms: Counter[str] = field(default_factory=Counter)


class DoorbellCore:
    """Subclasses set `agent_id` and `min_interval_s` and implement `on_message` / `flush`."""

    agent_id: str
    min_interval_s: float

    def __init__(
        self, db: Database, limits: Limits, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.db, self.limits = db, limits
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._pending = _Pending()
        self._last_sent: float | None = None
        self._last_seq = 0
        db.__dict__.setdefault("bells", []).append(
            self
        )  # told when a rule's quiet time ends (hub/rules/tick.py)

    async def quiet_ended(self, agent_id: str) -> None:
        """Ring once for what is unread, if this bell is the agent's: whatever it was holding may be gone with a restart."""
        if agent_id != getattr(self, "agent_id", None):
            return
        if self._pending.count:  # still here: due now
            self._pending.due = self._clock().timestamp()
            return
        rows = await self.db.fetchall(
            "SELECT m.seq FROM members mem JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
            f" WHERE mem.agent_id=:me AND m.sender_id != :me AND NOT {received.received_sql()} ORDER BY m.seq DESC LIMIT 20",
            {"me": agent_id},
        )
        for r in rows:
            if row := await self._triage(r["seq"]):
                await self._accumulate(row)
                return

    async def _audit_status(self, prefix: str, out_action: str, in_action: str) -> dict[str, Any]:
        """Shared, secret-free part of status(): last ok in/out and failures in the last 24 h, from the audit log."""

        async def last(action: str) -> str | None:
            r = await self.db.fetchone(
                "SELECT MAX(at) AS at FROM audit_log WHERE agent_id = ? AND action = ?",
                (self.agent_id, action),
            )
            return r["at"] if r else None

        since = self._ts(self._clock() - timedelta(hours=24))
        f = await self.db.fetchone(
            "SELECT COUNT(*) AS n, MAX(at) AS at FROM audit_log WHERE agent_id = ? AND action LIKE ?"
            " AND json_extract(detail, '$.ok') = 0 AND at > ?",
            (self.agent_id, prefix + ".%", since),
        )
        return {
            "last_in": await last(in_action),
            "last_out": await last(out_action),
            "failures_24h": f["n"] if f else 0,
            "last_failure": f["at"] if f else None,
        }

    def _ts(self, dt: datetime | None = None) -> str:
        return (dt or self._clock()).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    async def _wake_cfg(self) -> dict[str, Any]:
        """The bridged agent's `wake` JSON, used ONLY for quiet_hours / min_interval_s. Its type is
        `none` (the hub dispatcher must not also ring it); anything else is warned about at start."""
        a = await self.db.fetchone("SELECT wake FROM agents WHERE id = ?", (self.agent_id,))
        try:
            return json.loads(a["wake"]) if a and a["wake"] else {}
        except ValueError:
            return {}

    async def _triage(self, seq: int, extra_rooms: frozenset[str] = frozenset()) -> Any | None:
        """The message row (id, sender_id, room_id, rkind, rname) if it should ring the doorbell: a DM, a
        mention, notify=all, or (`extra_rooms`: room ids/names) a room the bridge was told to carry."""
        row = await self.db.fetchone(
            "SELECT m.id, m.sender_id, m.mentions, m.cc, m.room_id, r.kind AS rkind, r.name AS rname"
            " FROM messages m JOIN rooms r ON r.id = m.room_id WHERE m.seq = ?",
            (seq,),
        )
        if row is None or row["sender_id"] == self.agent_id:
            return None
        mem = await self.db.fetchone(
            "SELECT mem.notify FROM members mem JOIN agents a ON a.id = mem.agent_id"
            " WHERE mem.room_id = ? AND mem.agent_id = ? AND a.revoked_at IS NULL",
            (row["room_id"], self.agent_id),
        )
        if mem is None or mem["notify"] == "none":
            return None
        try:
            mentions = set(json.loads(row["mentions"]) if row["mentions"] else [])
        except ValueError:
            mentions = set()
        if self.agent_id in json.loads(
            row["cc"] or "[]"
        ):  # ROOM-ADDRESSING: for its information only
            return None
        carried = row["room_id"] in extra_rooms or (row["rname"] or "\0") in extra_rooms
        if not (
            row["rkind"] == "dm"
            or self.agent_id in mentions
            or (
                mem["notify"] == "all"  # ROOM-ADDRESSING: not while `on`
                and (row["rkind"] == "dm" or await addressed.addressing_mode(self.db) != "on")
            )
            or carried
            or await addressed.thread_reply_for(self.db, seq, self.agent_id)  # THREAD-RING
        ):
            return None
        if not await notices.rings(self.db, seq, self.agent_id):
            return None  # a task_update rings its assignee and poster only
        return row

    async def _accumulate(self, row: Any) -> None:
        p = self._pending
        first = p.count == 0
        p.count += 1
        p.last_message_id, p.last_sender, p.last_room_id = (
            row["id"],
            row["sender_id"],
            row["room_id"],
        )
        if first:
            now = self._clock().timestamp()
            interval = float((await self._wake_cfg()).get("min_interval_s", self.min_interval_s))
            p.due = now if self._last_sent is None else max(now, self._last_sent + interval)

    async def _gate(self, *, wakes: bool = True) -> str | None:
        """'paused' (global pause) or 'quiet' (quiet hours; for a ring, also the agent's rules) while it must be held, else None.
        The pending ring is kept and rescheduled: one coalesced ring when the hold ends."""
        p = self._pending
        if await Limits.is_paused(self.db):
            p.due = self._clock().timestamp() + 60
            return "paused"
        quiet, ends = quiet_state((await self._wake_cfg()).get("quiet_hours"), self._clock(), "UTC")
        if quiet and ends is not None:
            p.due = ends.timestamp()
            return "quiet"
        if wakes and await rules.hold_wake(self.db, self.agent_id):
            p.due = self._clock().timestamp() + 60
            return "quiet"
        return None

    async def _decide(self, seq: int) -> None:
        """`on_message` for the loop (alive.Rows catches and counts what fails): an error says which message it was."""
        try:
            await self.on_message(seq)
        except Exception:
            log.exception("bridge doorbell: message not handled", extra={"seq": seq})
            raise

    async def _pump(self, notifier: Any) -> None:
        """Feed every new message seq (never history) to on_message, and flush once a second."""
        # the agent behind a bridge is reached here and answers from there: it never asks the hub for its messages itself
        with contextlib.suppress(Exception):
            await forward.opened(self.db, self.agent_id)
        top = await self.db.fetchone("SELECT COALESCE(MAX(seq), 0) AS s FROM messages")
        self._last_seq = top["s"] if top else 0
        tap, rows = notifier.tap(maxsize=5000), alive.Rows()
        try:
            while True:
                try:
                    _t, data = await asyncio.wait_for(tap.queue.get(), 1.0)
                    seq = int(data["seq"])
                    if seq > self._last_seq:
                        self._last_seq = seq
                        await rows.each(self._decide(seq))
                except TimeoutError:
                    pass
                with contextlib.suppress(Exception):
                    await self.flush()
                    if rows.well:
                        alive.beat()
        finally:
            notifier.untap(tap)

    async def on_message(self, seq: int) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def flush(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError
