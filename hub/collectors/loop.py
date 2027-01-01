"""The clock of the collectors: calendar, then mail, then the sender's own tick, every 30 s.

    await loop(db, sender, lambda: RealGoogle({"gmail": ..., "calendar": ...}), Config(...))

Each has its own mode, off | shadow | on (hub_state `collect_calendar_mode`, `collect_gmail_mode` over the settings), off by
default. on: items are written, and the sender says what its own mode allows. shadow: items are written only while nothing can
leave, so a collector in shadow rests as long as the sender is `on`. Off or resting, it is not expected to succeed: no alarm.

Sources (hub/sources) take their turns here too, each with its own account, cursor, backoff and alarm: Personal Gmail and the
calendar are the two collectors above, read for the sort queue also while their part is off; every other source is read only
while sorting is not off, and another Gmail or calendar makes items when the Mail or Calendar part does. With no source
connected and sorting off, nothing here differs.

What fails is retried at its next turn, after a rate limit later and later. After a refused sign-in Google is not asked again
until the stored token is another one. Neither says anything here: the sender tells him once when a collector has had no success
for 10 min ("it may need a new sign-in"). Only error codes and class names are logged."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from hub import alive, clockguard
from hub.collectors import calendar, config, gmail
from hub.collectors.config import Config
from hub.collectors.google import Google, GoogleError, Which
from hub.db.conn import Database
from hub.items import store
from hub.items.sender import Sender
from hub.items.store import iso
from hub.sources import drive, imessage, queue
from hub.sources import hand as handing
from hub.sources.base import SourceError
from hub.sources.registry import PERSONAL, Accounts

log = logging.getLogger("hub.collectors")

TICK_S = 30
JITTER = timedelta(seconds=5)  # a turn that comes a little early still counts
SLOWER = (60, 120, 240, 300)  # seconds, one rate limit after the other
PURGE_EVERY = timedelta(days=1)
KEEP_EVENTS = timedelta(days=45)  # longer than the calendar looks ahead
EVERY = {"gmail": 30, "calendar": 60, "drive": 60, "imessage": 30}  # seconds


@dataclass
class _Job:
    name: str
    which: Which
    mode_key: str
    every: timedelta
    account: str = PERSONAL
    not_before: datetime | None = None
    limited: int = 0  # rate limits in a row
    refused: str | None = None  # the token Google did not take
    resting: bool = False
    items: bool = False  # this turn: does it write items?

    @property
    def present(self) -> bool:
        return self.name in (calendar.NAME, gmail.NAME)


class Collectors:
    def __init__(
        self,
        db: Database,
        sender: Sender,
        make_google: Callable[[], Google],
        cfg: Config,
        *,
        accounts: Accounts | None = None,
    ) -> None:
        """`make_google` is called when the first collector is switched on, not before."""
        self.db, self.sender, self.cfg = db, sender, cfg
        self._make, self._google = make_google, None
        self.accounts = accounts or Accounts(make_google)
        self.jobs = (
            _Job(calendar.NAME, "calendar", config.CALENDAR_MODE_KEY, timedelta(seconds=60)),
            _Job(gmail.NAME, "gmail", config.GMAIL_MODE_KEY, timedelta(seconds=30)),
        )
        self._more: dict[str, _Job] = {}  # by collector name: the other sources
        self._purged: datetime | None = None

    async def turn(self, now: datetime) -> None:
        for job in (*self.jobs, *await self._others()):
            try:
                if await self._switch(job, now) and (
                    job.not_before is None or now >= job.not_before - JITTER
                ):
                    await self._run(job, now)
            except Exception as e:  # noqa: BLE001  one that fails never stops the other
                log.error("collector %s failed: %s", job.name, type(e).__name__)
        try:
            await self._purge(now)
        except Exception as e:  # noqa: BLE001
            log.error("sort queue cleanup failed: %s", type(e).__name__)
        try:
            await self.sender.tick(now)
            alive.beat()  # a source that fails has its own notice ("No news from mail")
        except Exception as e:  # noqa: BLE001
            log.error("sender tick failed: %s", type(e).__name__)

    async def _others(self) -> list[_Job]:
        try:
            rows = await self.db.fetchall("SELECT * FROM sources ORDER BY id")
        except Exception as e:  # noqa: BLE001  the present two still run
            log.error("the sources could not be listed: %s", type(e).__name__)
            return []
        out = []
        for r in rows:
            if r["collector"] in (calendar.NAME, gmail.NAME) or r["kind"] not in EVERY:
                continue
            key = {"gmail": config.GMAIL_MODE_KEY, "calendar": config.CALENDAR_MODE_KEY}
            job = self._more.get(r["collector"]) or _Job(
                r["collector"],
                r["kind"],
                key.get(r["kind"], ""),
                timedelta(seconds=EVERY[r["kind"]]),
                r["account"],
            )
            self._more[job.name] = job
            out.append(job)
        return out

    async def _part(self, job: _Job) -> str:
        default = self.cfg.calendar_mode if job.which == "calendar" else self.cfg.gmail_mode
        return await config.mode(self.db, job.mode_key, default)

    async def _switch(self, job: _Job, now: datetime) -> bool:
        """Is it to run? Tells the board when that changes."""
        if job.which == "imessage":  # also when it is off: the ticks, for allow-chats
            await imessage.publish(self.db, self.cfg)
        source = await handing.row_of(self.db, job.name)
        queued = bool(source and source["state"] == "on") and (
            await config.sorter_mode(self.db, self.cfg) != "off"
        )
        items = False
        if job.which not in ("drive", "imessage"):
            mode = await self._part(job)
            resting = mode == "shadow" and await self.sender.mode() == "on"
            if resting and not job.resting:
                log.warning("collector %s is in shadow and rests while the sender is on", job.name)
            job.resting = resting
            items = mode != "off" and not resting
        if job.present and source is not None and source["state"] != "on":
            items = False  # disconnected: not read, whatever the part says
        elif not job.present:
            items = items and queued  # another account is read only while sorting is on
        job.items = items
        wanted = items or queued
        if source is not None:
            await self._since(source, queued, now)
        row = await self.db.fetchone("SELECT on_since FROM collectors WHERE name=?", (job.name,))
        if wanted != bool(row and row["on_since"]):
            async with self.db.write() as c:
                if wanted:
                    await store.collector_on(c, job.name, now)
                else:
                    await store.collector_off(c, job.name)
            job.not_before, job.refused, job.limited = None, None, 0
        return wanted

    async def _since(self, source: Any, queued: bool, now: datetime) -> None:
        """From when on its things are queued: sorting that starts again starts at now."""
        if queued == ("since" in handing.options(source)):
            return
        async with self.db.write() as c:
            if queued:
                await c.execute(
                    "UPDATE sources SET options=json_set(options, '$.since', ?) WHERE id=? AND state='on'",
                    (iso(now), source["id"]),
                )
            else:
                await c.execute(
                    "UPDATE sources SET options=json_remove(options, '$.since') WHERE id=?",
                    (source["id"],),
                )

    async def _run(self, job: _Job, now: datetime) -> None:
        job.not_before = now + job.every
        if job.which == "imessage":  # the Messages reader on the Mini, no sign-in
            try:
                await imessage.run_once(self.db, now, self.cfg, name=job.name)
            except SourceError as e:
                log.warning("collector %s: %s (%s)", job.name, e.kind, e.code)
            return
        if job.present:
            google = self._google = self._google or self._make()
        else:
            google = self.accounts.of(job.which, job.account)
        if job.refused is not None:
            if await google.token_id(job.which) == job.refused:
                return
            job.refused = None
        try:
            await self._pass(job, google, now)
        except GoogleError as e:
            log.warning("collector %s: %s (%s)", job.name, e.kind, e)
            if e.kind == "signed_out":
                job.refused = e.token
            if e.kind == "rate_limited":
                wait = SLOWER[min(job.limited, len(SLOWER) - 1)]
                job.not_before, job.limited = now + timedelta(seconds=wait), job.limited + 1
                return
        job.limited = 0

    async def _pass(self, job: _Job, google: Google, now: datetime) -> None:
        if job.which == "drive":
            await drive.run_once(self.db, google, now, self.cfg, name=job.name)
            return
        run = calendar.run_once if job.which == "calendar" else gmail.run_once
        more: dict[str, Any] = {} if job.present else {"name": job.name}
        if not job.items:
            more["items"] = False
        await run(self.db, self.sender, google, now, self.cfg, **more)

    async def _purge(self, now: datetime) -> None:
        """Once a day: finished pointers (ids and times, no words) older than what he chose to keep."""
        if self._purged is not None and now - self._purged < PURGE_EVERY:
            return
        if await clockguard.holds():
            return
        self._purged = now
        before = now - timedelta(days=await config.keep_days(self.db))
        old = "SELECT 1 FROM sort_queue WHERE state IN ('done','dropped') AND queued_at < ? LIMIT 1"
        if await self.db.fetchone(old, (iso(before),)) is None:
            return
        async with self.db.write() as c:
            await queue.purge(c, before, now - KEEP_EVENTS)


async def loop(
    db: Database,
    sender: Sender,
    make_google: Callable[[], Google],
    cfg: Config,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    accounts: Accounts | None = None,
) -> None:
    collectors = Collectors(db, sender, make_google, cfg, accounts=accounts)
    while True:
        await collectors.turn(clock())
        await asyncio.sleep(TICK_S)
