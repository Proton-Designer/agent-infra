"""The one sender: every notice to Ayman about shared sources leaves through here, or not at all.

    sender = Sender(db, push, Config(mode="shadow", tz="America/Chicago"))
    await sender.plan(c, result, now)   after store.upsert / cancel_missing, in the same transaction
    await sender.put(c, item_id, notice, now)   a notice of another part of the hub (an owner's result): same queue, same rules
    await sender.tick(now)              every 30 s, and right after a collector committed: plan ahead, send, withdraw, watch
    await sender.stop(now) / resume(now) / ack(item_id, button, now)

Mode `off | shadow | on` (hub_state `items_sender_mode` overrides the setting, as in hub/delivery/unread.py). off: nothing is
planned. shadow: rows are written with state `shadow` and nothing leaves. on: it sends. Leaving `on` withdraws what the push
service holds; the rows wait as `shadow`, and those still ahead count again when it is switched back on.

No push twice, none lost: that holds while the push service can be asked. Its cache ends 12 h after a delivery, so after a
crash in the middle of a push AND more than 12 h off, a notice still worth sending goes out again (it replaces the first on
the phone, same id). A row is committed as `sending` before the push and as sent/scheduled after it. One found in
`sending` later (a crash, or an answer that never came) is looked up at the push service first and only sent again when it is not
there; the row's push_id is fixed by item, purpose, revision and slot, so a second copy would also replace the first.

Without `Config.titles` a push holds no word from outside (ADR 0008: hosted ntfy reads it): the hub's own words, the kind of
thing, times and a gate. A notice of another part of the hub says so with `Notice.bare`; without it only the kind is said. The
hub's own screen may show `text` of a digest row and the item's title.

Critical reminders are handed over up to 24 h ahead, so they go out with the Mini off. Known limit: so does the reminder of a
call that is cancelled while the Mini is off.

NtfyPush follows docs.ntfy.sh (read 2026-12-28):
  publish/#scheduled-delivery   `At:` takes a Unix time; 10 seconds to 3 days ahead; a scheduled message stays in the server's
                                cache for 12 h after its delivery
  same, updating / canceling    publishing to /<topic>/<sequence_id> again before delivery replaces the scheduled message; DELETE
                                /<topic>/<sequence_id> removes it, "so it will never be delivered"; moving a message ahead again
                                and again is their dead man's switch
  subscribe/api/                `poll=1` returns the cache and closes, `sched=1` adds what is not delivered yet, `sequence_id`
                                is a field of a message; a replay over 10 MB is cut and says `X-Messages-Truncated: 1`"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

import aiosqlite
import httpx

from hub.db.conn import Database
from hub.db.util import new_id
from hub.delivery.wake import (
    HTTP_TIMEOUT_S,
    WakePolicy,
    _https_url,
    _public,
    keychain_secret,
    resolve_host,
)
from hub.items import plan, store
from hub.items.plan import Notice
from hub.items.store import Result, iso, when
from hub.messages import attention

log = logging.getLogger("hub.items")

MODES = ("off", "shadow", "on")
MODE_KEY, STOP_KEY, QUIET_KEY = "items_sender_mode", "items_sender_stopped", "items_quiet_push"
BUTTONS = ("got_it", "duplicate", "wrong")
MIN_AHEAD = timedelta(seconds=10)  # the push service schedules nothing nearer than this
# the last one repeats: no longer, or a reminder would still be waiting when the push service is back
BACKOFF_S = (30, 60, 120, 240, 300)
MAX_ATTEMPTS = 40  # about three hours
REPEAT_AFTER = timedelta(minutes=10)
MAX_PER_REVISION = 2  # pushes about one state of a thing, besides its reminders
OWN_SLOTS = ("reminder", "alarm", "digest")  # purposes that limit falls outside of
DIGEST_LINES = 10
MAX_BYTES = 4000  # over 4096 the push service delivers a file to download instead of the text
DEAF = timedelta(minutes=10)  # a collector without a success for this long
QUIET_ID = "hub-quiet"
QUIET_TEXT = "The Mini has gone quiet. Reminders may be out of date."
QUIET_AHEAD, QUIET_EVERY = timedelta(minutes=25), timedelta(minutes=10)


class PushError(Exception):
    """A push call that did not end in a clear yes. Its text is a short code, never a URL."""


class Unreachable(PushError):
    """Nobody answered: the rest of this pass would only wait for the same timeout."""


class Push(Protocol):
    async def send(self, push_id: str, text: str, at: datetime | None, critical: bool) -> None:
        """Now, or at `at`. Again with the same id before delivery = replaces it."""

    async def cancel(self, push_id: str) -> None:
        """A scheduled push never arrives. No error if there is none."""

    async def find(self, push_id: str) -> bool:
        """Did the service accept this one? Raises when it cannot be sure."""
        ...


@dataclass(frozen=True)
class Config:
    mode: str = "off"
    tz: str = "America/Chicago"
    # titles, places and the text of other parts of the hub in a push. The text is made when a notice is queued: switched off
    # again, what is queued already (24 h at most) keeps its words
    titles: bool = False


def push_id(item_id: str, purpose: str, revision: int, slot: str) -> str:
    key = f"{item_id}|{purpose}|{revision}|{slot}"
    return "i" + hashlib.sha256(key.encode()).hexdigest()[:40]


class Sender:
    def __init__(self, db: Database, push: Push, cfg: Config) -> None:
        self.db, self.push, self.cfg = db, push, cfg
        self._lock = asyncio.Lock()  # one drain at a time
        self._up_since: datetime | None = None
        self._last_tick: datetime | None = None

    async def mode(self) -> str:
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (MODE_KEY,))
        return self._mode_of(row)

    def _mode_of(self, row: aiosqlite.Row | None) -> str:
        if row and row["value"] in MODES:
            return row["value"]
        return self.cfg.mode if self.cfg.mode in MODES else "off"

    # ---- into the queue ------------------------------------------------------------------------
    async def plan(self, c: aiosqlite.Connection, result: Result, now: datetime) -> None:
        """What this sighting is worth, in the transaction that stored it."""
        if result.item_id is None:
            return
        item = await store.get(c, result.item_id)
        assert item is not None  # stored just now, in this transaction
        told = await _one(
            c,
            # the last notice was replaced before it went out: what it would have said is still unsaid
            "SELECT 1 FROM item_outbox WHERE item_id=? AND revision=? AND purpose IN ('change','cancelled')"
            " AND slot='' AND state='canceled' AND last_error='superseded'",
            (item.id, item.revision - 1),
        )
        notice = plan.news(item, result, now, self.cfg.tz, owed=told is not None)
        if notice:
            await self.put(c, item.id, notice, now)
        await self._remind(c, item, now, await _watching_since(c))

    async def put(
        self, c: aiosqlite.Connection, item_id: str, notice: Notice, now: datetime
    ) -> None:
        """Queue it for the item's present revision. The same notice twice is one row; a third push about one revision goes to
        the digest."""
        mode = self._mode_of(await _one(c, "SELECT value FROM hub_state WHERE key=?", (MODE_KEY,)))
        if mode == "off":
            return
        item = await store.get(c, item_id)
        if item is None:
            raise LookupError(f"no item {item_id}")
        if item.state == "candidate" and notice.cls == "now":
            return  # an agent's word with no id behind it is never pushed: a line of the digest at most
        if notice.cls == "now" and notice.purpose not in OWN_SLOTS:
            n = await _one(
                c,
                "SELECT COUNT(*) AS n FROM item_outbox WHERE item_id=? AND revision=? AND class='now'"
                " AND state NOT IN ('canceled','expired','failed')"
                " AND purpose NOT IN ('reminder','alarm','digest') AND NOT (purpose=? AND slot=?)",
                (item_id, item.revision, notice.purpose, notice.slot),
            )
            assert n is not None  # an aggregate always returns a row
            if n["n"] >= MAX_PER_REVISION:
                at = plan.next_digest(now, self.cfg.tz)
                notice = replace(notice, cls="digest", send_at=at)
        if notice.send_at >= notice.expires_at:
            return
        text = notice.text
        if notice.cls == "now":
            if not self.cfg.titles:
                text = notice.bare or f"News on the hub: {plan.kind_word(item.kind, item.detail)}"
            text = text.encode()[:MAX_BYTES].decode(errors="ignore")
        await c.execute(
            # the same notice again is no error; anything else the table refuses is (OR IGNORE would lose it silently)
            "INSERT INTO item_outbox(id, item_id, purpose, revision, slot, push_id, text, class, critical,"
            " send_at, expires_at, state, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (
                new_id(),
                item_id,
                notice.purpose,
                item.revision,
                notice.slot,
                push_id(item_id, notice.purpose, item.revision, notice.slot),
                text,
                notice.cls,
                int(notice.critical),
                iso(notice.send_at),
                iso(notice.expires_at),
                "waiting" if mode == "on" else "shadow",
                iso(now),
            ),
        )

    async def _remind(
        self, c: aiosqlite.Connection, item: store.Item, now: datetime, since: datetime | None
    ) -> None:
        told = await _one(
            c,
            "SELECT send_at FROM item_outbox WHERE item_id=? AND revision=? AND purpose='change' AND slot='' AND class='now'"
            " AND state NOT IN ('failed','expired')",
            (item.id, item.revision),
        )
        for n in plan.reminders(
            item,
            now,
            self.cfg.tz,
            told_at=when(told["send_at"]) if told else None,
            watching_since=since,
        ):
            await self.put(c, item.id, n, now)

    # ---- the clock -----------------------------------------------------------------------------
    async def tick(self, now: datetime) -> None:
        if self._last_tick is None or now - self._last_tick > DEAF / 2:
            # started, or the machine slept: nobody can have succeeded meanwhile
            self._up_since = now
        self._last_tick = now
        mode = await self.mode()
        async with self.db.write() as c:
            await store.settle_delivered(c, now)
            await self._align(c, mode, now)
            if mode != "off":
                await self._alarms(c, now)
                since = await _watching_since(c)
                for r in await _all(
                    c,
                    "SELECT * FROM items WHERE kind='calendar' AND start_at > ? AND start_at <= ?",
                    (iso(now), iso(now + plan.NEAR)),
                ):
                    await self._remind(c, store.Item.of(r), now, since)
            if mode == "on":
                await self._unanswered(c, now)
                if not await _stopped(c):
                    await self._digest(c, now)
        await self.drain(now)
        await self._quiet_push(mode, now)

    async def _align(self, c: aiosqlite.Connection, mode: str, now: datetime) -> None:
        """Rows follow the mode. Turned off: held back, and withdrawn from the push service. Turned on: what is still ahead."""
        if mode == "on":
            await c.execute(
                # one the push service may still hold (it could not be withdrawn) is looked up before it is sent again
                "UPDATE item_outbox SET state=CASE WHEN at_service=1 THEN 'sending' ELSE 'waiting' END, updated_at=?"
                " WHERE state='shadow' AND (send_at > ?"
                # and the alarm of a collector that is still failing
                " OR (purpose='alarm' AND slot IN (SELECT alarm_at FROM collectors WHERE alarm=1)))",
                (iso(now), iso(now)),
            )
        else:
            await c.execute(
                "UPDATE item_outbox SET at_service=CASE WHEN state='sending' THEN 1 ELSE at_service END, state='shadow',"
                " attempts=0, updated_at=? WHERE state IN ('waiting','sending','scheduled')",
                (iso(now),),
            )

    async def _alarms(self, c: aiosqlite.Connection, now: datetime) -> None:
        assert self._up_since is not None  # set at the top of tick
        await c.execute(  # of a collector that works again or was switched off meanwhile
            "UPDATE item_outbox SET state='canceled', last_error='recovered', updated_at=? WHERE purpose='alarm'"
            " AND state='waiting' AND slot NOT IN (SELECT alarm_at FROM collectors WHERE alarm=1)"
            # an alarm of another part of the hub (hub/owners: an agent does not answer) is not a collector's
            " AND item_id IN (SELECT item_id FROM item_aliases WHERE source='system' AND outside_id LIKE 'collector:%')",
            (iso(now),),
        )
        for r in await _all(
            c, "SELECT * FROM collectors WHERE on_since IS NOT NULL AND alarm=0 ORDER BY name"
        ):
            ok = when(r["last_ok"] or r["on_since"])
            assert ok is not None
            if now - max(ok, self._up_since) <= DEAF:
                continue
            await c.execute(
                "UPDATE collectors SET alarm=1, alarm_at=? WHERE name=?", (iso(now), r["name"])
            )
            item_id = await _hub_item(c, store.collector_alias(r["name"]), now)
            text = (
                "No news from {} for 10 min. Items may be out of date; it may need a new sign-in."
            )
            source = r["name"].partition(":")[0]  # without a calendar's label
            waits = attention.quiet_until(now) or now
            await self.put(
                c,
                item_id,
                Notice(
                    "alarm",
                    iso(now),
                    text.format(r["name"]),
                    "now",
                    False,
                    waits,
                    waits + plan.KEEP,
                    bare=text.format(source),
                ),
                now,
            )

    async def _unanswered(self, c: aiosqlite.Connection, now: datetime) -> None:
        """A critical push without an answer: said once more, then it goes to the digest. Reminders repeat by their slots."""
        for r in await _all(
            c,
            "SELECT o.* FROM item_outbox o JOIN items i ON i.id=o.item_id AND i.revision=o.revision"
            " WHERE o.state='sent' AND o.class='now' AND o.critical=1 AND o.ack IS NULL AND o.sent_at <= ?"
            " AND o.expires_at > ? AND o.purpose != 'reminder' AND o.slot IN ('','repeat')"
            " AND COALESCE(i.outcome,'') != 'owner_acted'",
            (iso(now - REPEAT_AFTER), iso(now)),
        ):
            again = r["slot"] == ""
            expires = when(r["expires_at"])
            assert expires is not None
            await self.put(
                c,
                r["item_id"],
                Notice(
                    r["purpose"],
                    "repeat" if again else "digest",
                    r["text"],
                    "now" if again else "digest",
                    again,
                    now if again else plan.next_digest(now, self.cfg.tz),
                    expires,
                    bare=r["text"],  # as it was pushed the first time
                ),
                now,
            )

    async def _digest(self, c: aiosqlite.Connection, now: datetime) -> None:
        """8:00 and 18:00: everything that waits for the digest becomes ONE push. Without titles it only counts, by kind."""
        rows = await _all(
            c,
            "SELECT o.id, o.text, i.kind, i.detail FROM item_outbox o JOIN items i ON i.id=o.item_id"
            " WHERE o.state='waiting' AND o.class='digest' AND o.send_at <= ? AND o.expires_at > ? ORDER BY o.send_at, o.id",
            (iso(now), iso(now)),
        )
        if not rows:
            return
        lines = [r["text"] for r in rows[:DIGEST_LINES]]
        if len(rows) > DIGEST_LINES:
            lines.append(f"and {len(rows) - DIGEST_LINES} more on the hub")
        kinds = Counter(plan.kind_word(r["kind"], json.loads(r["detail"])) for r in rows)
        counts = ", ".join(f"{n} {kind}{'s' if n > 1 else ''}" for kind, n in kinds.items())
        item_id = await _hub_item(c, ("system", "digest"), now)
        waits = attention.quiet_until(now) or now
        await self.put(
            c,
            item_id,
            Notice(
                "digest",
                iso(now),
                "Digest: " + " | ".join(lines),
                "now",
                False,
                waits,
                waits + plan.KEEP,
                bare=f"Digest: {counts}, on the hub",
            ),
            now,
        )
        for r in rows:
            await c.execute(
                "UPDATE item_outbox SET state='sent', sent_at=?, updated_at=? WHERE id=?",
                (iso(now), iso(now), r["id"]),
            )

    # ---- out of the queue ----------------------------------------------------------------------
    async def drain(self, now: datetime) -> None:
        async with self._lock:
            await self._withdraw(now)
            if await self.mode() != "on":
                return
            await self._look_up(now)
            async with self.db.write() as c:
                await c.execute(
                    "UPDATE item_outbox SET state='expired', updated_at=? WHERE state='waiting' AND expires_at <= ?",
                    (iso(now), iso(now)),
                )
                stopped = await _stopped(c)
            for r in await self.db.fetchall(
                "SELECT * FROM item_outbox WHERE state='waiting' AND class='now'"
                " AND (send_at <= ? OR purpose='reminder') ORDER BY critical DESC, send_at",
                (iso(now),),
            ):
                if not r["critical"] and (stopped or _asleep(r, now)):
                    continue
                if _due_again(r, now) and not await self._send(r, now):
                    break
            await self._withdraw(now)  # changed while its push was under way

    async def _send(self, r: aiosqlite.Row, now: datetime) -> bool:
        """False = the push service cannot be reached."""
        at = when(r["send_at"])
        assert at is not None
        ahead = at if at - now >= MIN_AHEAD else None
        async with self.db.write() as c:
            cur = await c.execute(
                "UPDATE item_outbox SET state='sending', attempts=attempts+1, updated_at=? WHERE id=? AND state='waiting'",
                (iso(now), r["id"]),
            )
            if cur.rowcount != 1:
                return True  # canceled since it was read
        try:
            await self.push.send(r["push_id"], r["text"], ahead, bool(r["critical"]))
        except Exception as e:  # noqa: BLE001  it may have arrived all the same: looked up before it is sent again
            await self._failed(r["id"], e, now)
            return not isinstance(e, Unreachable)
        await self._accepted(r["id"], ahead, now)
        return True

    async def _accepted(self, row_id: str, ahead: datetime | None, now: datetime) -> None:
        async with self.db.write() as c:
            await c.execute(
                "UPDATE item_outbox SET state=?, at_service=?, sent_at=?, last_error=NULL, updated_at=?"
                " WHERE id=? AND state='sending'",  # canceled meanwhile: stays canceled, and is withdrawn
                (
                    "scheduled" if ahead else "sent",
                    int(ahead is not None),
                    None if ahead else iso(now),
                    iso(now),
                    row_id,
                ),
            )
            await store.mark_told(c)

    async def _failed(self, row_id: str, error: Exception, now: datetime) -> None:
        """Stays `sending` (nobody knows) until it is looked up; after MAX_ATTEMPTS it is given up, visibly. Tries before its
        time do not count towards that: a reminder is handed over a day ahead, and an outage of a night must not cost it."""
        code = str(error) if isinstance(error, PushError) else type(error).__name__
        log.warning("push failed: %s", code)
        async with self.db.write() as c:
            await c.execute(
                "UPDATE item_outbox SET state=CASE WHEN attempts >= ? THEN 'failed' ELSE state END,"
                " attempts=CASE WHEN send_at > ? THEN MIN(attempts, ?) ELSE attempts END,"
                " last_error=?, updated_at=? WHERE id=? AND state='sending'",
                (MAX_ATTEMPTS, iso(now), len(BACKOFF_S), code[:80], iso(now), row_id),
            )

    async def _look_up(self, now: datetime) -> None:
        """Rows left in `sending`: did the push service get them?"""
        for r in await self.db.fetchall("SELECT * FROM item_outbox WHERE state='sending'"):
            if r["last_error"] and not _due_again(r, now):
                continue
            try:
                there = await self.push.find(r["push_id"])
            except Exception as e:  # noqa: BLE001  still unknown
                async with self.db.write() as c:
                    await c.execute(
                        "UPDATE item_outbox SET attempts=attempts+1 WHERE id=? AND state='sending'",
                        (r["id"],),
                    )
                await self._failed(r["id"], e, now)
                if isinstance(e, Unreachable):
                    return
                continue
            at = when(r["send_at"])
            if there:
                await self._accepted(r["id"], at if at and at > now else None, now)
                continue
            async with self.db.write() as c:
                await c.execute(
                    # looked up just now, so it may go at once: the wait was before the look
                    "UPDATE item_outbox SET state='waiting', at_service=0, last_error=NULL WHERE id=? AND state='sending'",
                    (r["id"],),
                )

    async def _withdraw(self, now: datetime) -> None:
        """What is canceled here must not arrive from there."""
        for r in await self.db.fetchall(
            "SELECT * FROM item_outbox WHERE at_service=1 AND state IN ('canceled','shadow')"
        ):
            try:
                await self.push.cancel(r["push_id"])
            except Exception as e:  # noqa: BLE001  tried again at every pass while it can still arrive
                code = str(e) if isinstance(e, PushError) else type(e).__name__
                log.warning("push not withdrawn: %s", code)
                if isinstance(e, Unreachable):
                    return
                if r["expires_at"] > iso(now):
                    continue
            async with self.db.write() as c:
                await c.execute(
                    "UPDATE item_outbox SET at_service=0 WHERE id=? AND state IN ('canceled','shadow')",
                    (r["id"],),
                )

    # ---- the dead man's push -------------------------------------------------------------------
    async def _quiet_push(self, mode: str, now: datetime) -> None:
        """Always 25 min ahead, moved on only while every collector works. If the Mini, the hub or a collector stops, nobody
        moves it and it arrives by itself."""
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (QUIET_KEY,))
        moved = when(row["value"]) if row and row["value"] else None
        on = await self.db.fetchall("SELECT last_ok FROM collectors WHERE on_since IS NOT NULL")
        try:
            if mode != "on" or not on:
                if moved is not None:
                    await self.push.cancel(QUIET_ID)
                    await self._keep(QUIET_KEY, "", now)
                return
            if any(not r["last_ok"] or r["last_ok"] < iso(now - DEAF) for r in on):
                return
            if moved is None or now - moved >= QUIET_EVERY:
                await self.push.send(QUIET_ID, QUIET_TEXT, now + QUIET_AHEAD, False)
                await self._keep(QUIET_KEY, iso(now), now)
        except Exception as e:  # noqa: BLE001  the next tick tries again
            log.warning("quiet push: %s", type(e).__name__)

    async def _keep(self, key: str, value: str, now: datetime) -> None:
        async with self.db.write() as c:
            await _keep(c, key, value, now)

    # ---- Ayman's words -------------------------------------------------------------------------
    async def stop(self, now: datetime) -> int:
        """Nothing that is queued arrives, and nothing new but critical goes out until `resume`. Returns how many pushes could
        NOT be withdrawn yet (the push service did not answer; tried again at every tick): say so, not "stopped"."""
        async with self.db.write() as c:
            await _keep(c, STOP_KEY, iso(now), now)
            for r in await _all(
                c,
                "SELECT DISTINCT item_id FROM item_outbox"
                " WHERE state IN ('waiting','sending','scheduled','shadow')",
            ):
                await store.cancel_queued(c, r["item_id"], now, "stop")
            await c.execute(  # and what he has already seen is not repeated
                "UPDATE item_outbox SET ack='got_it' WHERE state='sent' AND ack IS NULL"
            )
        await self.drain(now)
        left = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM item_outbox WHERE at_service=1 AND state IN ('canceled','shadow')"
        )
        assert left is not None  # an aggregate always returns a row
        return left["n"]

    async def resume(self, now: datetime) -> None:
        """New notices again, and those held since. What `stop` cancelled stays cancelled."""
        await self._keep(STOP_KEY, "", now)

    async def ack(
        self, item_id: str, button: Literal["got_it", "duplicate", "wrong"], now: datetime
    ) -> None:
        """His answer to whatever was pushed about this item so far: it is not repeated. Its later reminders still come."""
        if button not in BUTTONS:
            raise ValueError(f"button is one of {', '.join(BUTTONS)}")
        async with self.db.write() as c:
            await store.settle_delivered(c, now)
            await store.note(c, item_id, "ayman", {"ack": button}, now)
            await c.execute(
                "UPDATE item_outbox SET ack=?, updated_at=? WHERE item_id=? AND state='sent' AND ack IS NULL",
                (button, iso(now), item_id),
            )
            for r in await _all(
                c,
                "SELECT push_id FROM item_outbox WHERE item_id=? AND slot IN ('repeat','digest')"
                " AND state IN ('waiting','sending')",
                (item_id,),
            ):
                await store.cancel_queued(c, item_id, now, "answered", push_id=r["push_id"])


# ---- helpers ---------------------------------------------------------------------------------
async def _one(c: aiosqlite.Connection, sql: str, args: tuple = ()) -> aiosqlite.Row | None:
    async with c.execute(sql, args) as cur:
        return await cur.fetchone()


async def _all(c: aiosqlite.Connection, sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
    async with c.execute(sql, args) as cur:
        return list(await cur.fetchall())


async def _keep(c: aiosqlite.Connection, key: str, value: str, now: datetime) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'items')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at,"
        " updated_by=excluded.updated_by",
        (key, value, iso(now)),
    )


async def _stopped(c: aiosqlite.Connection) -> bool:
    row = await _one(c, "SELECT value FROM hub_state WHERE key=?", (STOP_KEY,))
    return bool(row and row["value"])


async def _watching_since(c: aiosqlite.Connection) -> datetime | None:
    """When the calendars had all been read once (None = one has not yet): an event first seen after that is a new one."""
    row = await _one(
        c,
        "SELECT CASE WHEN COUNT(last_ok)=COUNT(*) THEN MAX(on_since) END AS at FROM collectors WHERE on_since IS NOT NULL"
        " AND (name='calendar' OR name LIKE 'calendar:%')",
    )
    return when(row["at"]) if row else None


async def _hub_item(c: aiosqlite.Connection, alias: store.Alias, now: datetime) -> str:
    """The hub's own item that its own notices hang on."""
    got = await store.upsert(c, store.Seen(kind="system", aliases=(alias,), seen_at=now), now)
    assert got.item_id is not None  # never closed, so never purged
    return got.item_id


def _asleep(r: aiosqlite.Row, now: datetime) -> bool:
    """An ordinary push held up into the quiet hours waits them out; one planned for later already does."""
    return r["send_at"] <= iso(now) and attention.quiet_until(now) is not None


def _due_again(r: aiosqlite.Row, now: datetime) -> bool:
    if not r["attempts"] or not r["last_error"]:
        return True
    last = when(r["updated_at"])
    assert last is not None
    return now - last >= timedelta(seconds=BACKOFF_S[min(r["attempts"], len(BACKOFF_S)) - 1])


# ---- the push service ------------------------------------------------------------------------
class _NoTopic(logging.Filter):
    """httpx logs the address of every request, and whoever knows the topic can read it and write to it."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url

    def filter(self, record: logging.LogRecord) -> bool:
        return self.url not in record.getMessage()


class NtfyPush:
    """`target` has the shape of an ntfy wake: {"url": the topic, "token_item"?: the Keychain item of its access token}. The topic
    is a secret too, so it is never logged. Host and item are checked against the hub's allowlists at every call; an address that is no https URL raises here."""

    def __init__(
        self,
        target: dict[str, Any],
        policy: WakePolicy,
        *,
        http: httpx.AsyncClient | None = None,
        secret_reader: Callable[[str], str | None] = keychain_secret,
        resolver: Callable[[str], Awaitable[list[str]]] = resolve_host,
    ) -> None:
        self.target, self.policy = dict(target), policy
        self._http, self._secret, self._resolve = http, secret_reader, resolver
        url = str(httpx.URL(_https_url(target["url"]))).rstrip("/")  # as httpx writes it
        logging.getLogger("httpx").addFilter(_NoTopic(url))

    async def send(self, push_id: str, text: str, at: datetime | None, critical: bool) -> None:
        headers = {"Title": "Agent Hub", "Priority": "high" if critical else "default"}
        if at is not None:
            headers["At"] = str(int(at.timestamp()))
        await self._call("POST", f"/{push_id}", headers, text.encode())

    async def cancel(self, push_id: str) -> None:
        await self._call("DELETE", f"/{push_id}", {})

    async def find(self, push_id: str) -> bool:
        r = await self._call("GET", "/json?poll=1&sched=1", {})
        for line in r.text.splitlines():
            try:
                m = json.loads(line)
            except ValueError:
                raise PushError("bad_answer") from None
            if m.get("event") == "message" and m.get("sequence_id") == push_id:
                return True
        if r.headers.get("X-Messages-Truncated") == "1":
            raise PushError("replay_cut")  # it may be in the part that was left out
        return False

    async def _call(
        self, method: str, path: str, headers: dict[str, str], body: bytes | None = None
    ) -> httpx.Response:
        try:
            url = _https_url(self.target["url"])
            self.policy.check_http_target("ntfy", self.target)
            addrs = await self._resolve(urlparse(url).hostname or "")
        except ValueError:
            raise PushError("bad_target") from None
        except OSError:
            raise Unreachable("dns_error") from None
        if not addrs or not all(_public(a) for a in addrs):
            raise PushError("blocked_address")
        if "token_item" in self.target:
            token = await asyncio.to_thread(self._secret, self.target["token_item"])
            if not token:
                raise PushError("no_token")
            headers["Authorization"] = f"Bearer {token}"
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            r = await client.request(method, url.rstrip("/") + path, content=body, headers=headers)
        except httpx.HTTPError:
            raise Unreachable("http_error") from None
        finally:
            if self._http is None:
                await client.aclose()
        if r.status_code >= 300:
            raise PushError(f"http_{r.status_code}")
        return r
