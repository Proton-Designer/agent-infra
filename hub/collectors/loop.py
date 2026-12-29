"""The clock of the collectors: calendar, then mail, then the sender's own tick, every 30 s.

    await loop(db, sender, lambda: RealGoogle({"gmail": ..., "calendar": ...}), Config(...))

Each has its own mode, off | shadow | on (hub_state `collect_calendar_mode`, `collect_gmail_mode` over the settings), off by
default. on: items are written, and the sender says what its own mode allows. shadow: items are written only while nothing can
leave, so a collector in shadow rests as long as the sender is `on`. Off or resting, it is not expected to succeed: no alarm.

What fails is retried at its next turn, after a rate limit later and later. After a refused sign-in Google is not asked again
until the stored token is another one. Neither says anything here: the sender tells him once when a collector has had no success
for 10 min ("it may need a new sign-in"). Only error codes and class names are logged."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from hub import alive
from hub.collectors import calendar, config, gmail
from hub.collectors.config import Config
from hub.collectors.google import Google, GoogleError, Which
from hub.db.conn import Database
from hub.items import store
from hub.items.sender import Sender

log = logging.getLogger("hub.collectors")

TICK_S = 30
JITTER = timedelta(seconds=5)  # a turn that comes a little early still counts
SLOWER = (60, 120, 240, 300)  # seconds, one rate limit after the other


@dataclass
class _Job:
    name: str
    which: Which
    mode_key: str
    every: timedelta
    not_before: datetime | None = None
    limited: int = 0  # rate limits in a row
    refused: str | None = None  # the token Google did not take
    resting: bool = False


class Collectors:
    def __init__(
        self, db: Database, sender: Sender, make_google: Callable[[], Google], cfg: Config
    ) -> None:
        """`make_google` is called when the first collector is switched on, not before."""
        self.db, self.sender, self.cfg = db, sender, cfg
        self._make, self._google = make_google, None
        self.jobs = (
            _Job(calendar.NAME, "calendar", config.CALENDAR_MODE_KEY, timedelta(seconds=60)),
            _Job(gmail.NAME, "gmail", config.GMAIL_MODE_KEY, timedelta(seconds=30)),
        )

    async def turn(self, now: datetime) -> None:
        for job in self.jobs:
            try:
                if await self._switch(job, now) and (
                    job.not_before is None or now >= job.not_before - JITTER
                ):
                    await self._run(job, now)
            except Exception as e:  # noqa: BLE001  one that fails never stops the other
                log.error("collector %s failed: %s", job.name, type(e).__name__)
        try:
            await self.sender.tick(now)
            alive.beat()  # a source that fails has its own notice ("No news from mail")
        except Exception as e:  # noqa: BLE001
            log.error("sender tick failed: %s", type(e).__name__)

    async def _switch(self, job: _Job, now: datetime) -> bool:
        """Is it to run? Tells the board when that changes."""
        default = self.cfg.calendar_mode if job.which == "calendar" else self.cfg.gmail_mode
        mode = await config.mode(self.db, job.mode_key, default)
        resting = mode == "shadow" and await self.sender.mode() == "on"
        if resting and not job.resting:
            log.warning("collector %s is in shadow and rests while the sender is on", job.name)
        job.resting = resting
        wanted = mode != "off" and not resting
        row = await self.db.fetchone("SELECT on_since FROM collectors WHERE name=?", (job.name,))
        if wanted != bool(row and row["on_since"]):
            async with self.db.write() as c:
                if wanted:
                    await store.collector_on(c, job.name, now)
                else:
                    await store.collector_off(c, job.name)
            job.not_before, job.refused, job.limited = None, None, 0
        return wanted

    async def _run(self, job: _Job, now: datetime) -> None:
        job.not_before = now + job.every
        google = self._google = self._google or self._make()
        if job.refused is not None:
            if await google.token_id(job.which) == job.refused:
                return
            job.refused = None
        run = calendar.run_once if job.which == "calendar" else gmail.run_once
        try:
            await run(self.db, self.sender, google, now, self.cfg)
        except GoogleError as e:
            log.warning("collector %s: %s (%s)", job.name, e.kind, e)
            if e.kind == "signed_out":
                job.refused = e.token
            if e.kind == "rate_limited":
                wait = SLOWER[min(job.limited, len(SLOWER) - 1)]
                job.not_before, job.limited = now + timedelta(seconds=wait), job.limited + 1
                return
        job.limited = 0


async def loop(
    db: Database,
    sender: Sender,
    make_google: Callable[[], Google],
    cfg: Config,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    collectors = Collectors(db, sender, make_google, cfg)
    while True:
        await collectors.turn(clock())
        await asyncio.sleep(TICK_S)
