"""Is the hub at work, not only up? Every background loop says so itself; silence for too long means it is not.

    task = alive.start("doorbells", 600, wake.run())     in place of asyncio.create_task, with the longest silence allowed
    alive.beat()                                         in the loop, after a pass that ended WELL

A loop that catches its own errors beats only after a pass without one: a loop that fails at every turn is as dead as one that
ended. One bad row that a pass skips and logs is not a failed pass; a step that did not run is. A loop that never beats is late once
its limit is over, so forgetting the call shows by itself. A task that ends with an error is late at once; one that returns (a
bridge that could not set itself up) does not make the hub unready, but /readyz goes on naming it under `not_running`, so that a
bridge that is off is not silence. While the hub is stopping, a task that ends is no fault (`stopping`).

`outside`: this loop's work is asking somebody else's service (Gmail, Slack). When that service fails, the bridge has its own
notice, and the hub is not the one that is down: /readyz names the loop, and the hub stays ready. Otherwise one lost sign-in would
keep the off-site alarm (hub/delivery/deadman.py) from ever being set again.

Each late part says what would cure it (`repair`): "restart", which is what a stuck loop needs, "disk" (the disk is full: no
restart, for this part or for what is late beside it) or "none" (the keeper's own silence). The keeper (ops/keeper_look.py)
restarts a hub only for the first kind.

Two more parts are no loops of anyone else: one real write to the database a minute, and the free disk space. They run here, never
inside a request (a locked database holds a request for 5 s, and whoever asks waits 2).

Three readers: GET /readyz, the off-site alarm, and the log. `/healthz` stays "the process answers": a deploy waits for it, and a low
disk must not roll back the repair. Time is counted on the monotonic clock, which stands still while the Mac sleeps: loops that slept
with it are not late when it wakes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import time
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from hub.console import timefmt
from hub.db.conn import Database

log = logging.getLogger("hub.alive")

PROBE_KEY = "alive_probe"  # hub_state: the row the database check writes
LAG_KEY = "loop_lag"  # hub_state: {local day: {"longest_ms", "over_1s"}}: how long the whole hub stood still (read by ops/measure.py)
SLOW_KEY = "slow_db"  # hub_state: {local day: {"n", "longest_ms", "sites"}}: database work over a second (ops/measure.py)
START_KEY = "hub_start"  # hub_state: {local day: {"n", "longest_s"}}: from launchd's start to a hub at work (ops/measure.py)
START_WINDOW_S = 600  # a start noted longer ago than this was not this one
LAG_TICK_S = 1.0
PROBE_S = 60.0
PROBE_LIMIT_S = 300.0
MIN_FREE = 2 * 1024**3  # bytes; the machine's own warning comes long before, at 20 GiB


@dataclass
class Part:
    name: str  # plain words: Ayman reads it on his phone
    limit_s: float
    since: float  # monotonic: the start, then the last good pass
    at: datetime  # the same moment on the wall clock
    heard: bool = False
    ended: bool = False
    outside: bool = False
    returned: bool = False  # it ended by itself, without an error
    repair: str = "restart"  # or "disk" / "none": a restart of the hub would not cure it
    short: bool = False  # its last look read the disk, and there was too little room

    @property
    def disk_full(self) -> bool:
        """Read, and short of room. A look that ended or could not read the disk knows nothing of its room."""
        return self.short and not self.ended


@dataclass
class Alive:
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], datetime] = lambda: datetime.now(UTC)
    parts: list[Part] = field(default_factory=list)
    stopping: bool = False  # set first when the hub stops on purpose
    on_return: Callable[[], None] | None = None  # says that a part stopped by itself

    def add(
        self, name: str, limit_s: float, *, outside: bool = False, repair: str = "restart"
    ) -> Part:
        part = Part(name, limit_s, self.clock(), self.wall(), outside=outside, repair=repair)
        self.parts.append(part)
        return part

    def beat(self, part: Part) -> None:
        part.since, part.at, part.heard = self.clock(), self.wall(), True

    def _is_late(self, p: Part) -> bool:
        return p.ended or (not p.returned and self.clock() - p.since > p.limit_s)

    def late(self) -> list[Part]:
        """What stops the hub from being ready, the cause first: a disk found full before all, for with it nothing can be written and
        the database is late at the same moment. Then the shortest limit: when the database is stuck, every loop is late soon after,
        and the database is what to say."""
        out = [p for p in self.parts if self._is_late(p) and (p.ended or not p.outside)]
        return sorted(out, key=lambda p: (not p.disk_full, p.limit_s))

    def others_late(self) -> list[Part]:
        return [p for p in self.parts if self._is_late(p) and p.outside and not p.ended]

    def heard_all(self) -> bool:
        """Has every part done its work once since the start? Right after one nothing is late, and nothing is shown either."""
        return all(p.heard or p.outside or p.returned for p in self.parts)

    def report(self) -> dict[str, Any]:
        late = self.late()
        return {
            "status": "not ready" if late else "ready",
            "late": [_said(p) for p in late],
            "not_heard_yet": [p.name for p in self.parts if not (p.heard or p.ended or p.returned)],
            "not_running": [p.name for p in self.parts if p.returned],
            "late_elsewhere": [_said(p) for p in self.others_late()],
        }


def _said(p: Part) -> dict[str, Any]:
    at = p.at.isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        "part": p.name,
        "last_good_pass": at if p.heard else None,
        "allowed_silence_s": int(p.limit_s) if p.limit_s != float("inf") else None,
        "ended": p.ended,
        "repair": p.repair,
    }


# which hub the running code belongs to, and which part of it: a task inherits both from where it was started
_HUB: ContextVar[Alive | None] = ContextVar("alive_hub", default=None)
_MINE: ContextVar[Callable[[], None] | None] = ContextVar("alive_mine", default=None)
_PART: ContextVar[Part | None] = ContextVar("alive_part", default=None)


def open_hub() -> Alive:
    """The hub's lifespan calls it before it starts anything."""
    hub = Alive()
    _HUB.set(hub)
    return hub


def beat() -> None:
    """My pass ended well. Outside a loop that `start` started (a test, the CLI) it does nothing."""
    mine = _MINE.get()
    if mine is not None:
        mine()


class Rows:
    """For a loop that takes messages one by one: `each` catches the error of one, so that the next still has its turn. One bad row
    is not a failed pass; BAD_IN_A_ROW of them, with not one good between, is a loop that does nothing any more."""

    BAD_IN_A_ROW = 3

    def __init__(self) -> None:
        self.bad = 0

    async def each(self, work: Coroutine[Any, Any, Any]) -> None:
        try:
            await work
            self.bad = 0
        except Exception as e:  # noqa: BLE001
            self.bad += 1
            log.error("a message could not be handled: %s", type(e).__name__)

    @property
    def well(self) -> bool:
        return self.bad < self.BAD_IN_A_ROW


def start(
    name: str,
    limit_s: float,
    loop: Coroutine[Any, Any, None],
    *,
    outside: bool = False,
    repair: str = "restart",
) -> asyncio.Task[None]:
    hub = _HUB.get()
    if hub is None:
        return asyncio.create_task(loop)
    part = hub.add(name, limit_s, outside=outside, repair=repair)
    before, outer = _MINE.set(partial(hub.beat, part)), _PART.set(part)
    try:
        task = asyncio.create_task(loop)  # it copies the context here
    finally:
        _MINE.reset(before)
        _PART.reset(outer)
    task.add_done_callback(partial(_ended, hub, part, False))
    return task


def follow(name: str, task: asyncio.Task[None]) -> None:
    """A task without passes, like a server: it counts as working until it ends."""
    hub = _HUB.get()
    if hub is not None:
        part = hub.add(name, float("inf"))
        part.heard = True
        task.add_done_callback(partial(_ended, hub, part, True))


def _ended(hub: Alive, part: Part, always: bool, task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is None:
        if hub.stopping:
            return  # a server that was asked to close: it did as it was told
        if not always:
            part.returned = True
            log.warning("%s: does not run (it returned)", part.name)
            if hub.on_return is not None:
                hub.on_return()
            return
    part.ended = True
    if (
        not task.cancelled()
    ):  # cancelled = the hub is stopping, or something cut it off: nothing to add
        log.error("%s has ended", part.name, exc_info=task.exception())


class Lag:
    """How long nothing in the hub could run: a sleep of a second that takes three was held up for two. The Mac asleep does not
    count (the loop's clock stands still then)."""

    def __init__(self) -> None:
        self.longest = 0.0  # seconds, since the last `taken`
        self.over_1s = 0

    def add(self, late_s: float) -> None:
        self.longest = max(self.longest, late_s)
        self.over_1s += late_s > 1.0

    def taken(self, before: str | None, day: str) -> str:
        """What to store: the day's figures so far, with these added. Starts at nothing again."""
        old: dict[str, Any] = {}
        with contextlib.suppress(ValueError, TypeError):
            old = json.loads(before or "{}")
        days = old if isinstance(old, dict) else {}
        had = days.get(day)
        if not isinstance(had, dict) or not {"longest_ms", "over_1s"} <= had.keys():
            had = {"longest_ms": 0, "over_1s": 0}
        days[day] = {
            "longest_ms": max(had["longest_ms"], round(self.longest * 1000)),
            "over_1s": had["over_1s"] + self.over_1s,
        }
        self.longest, self.over_1s = 0.0, 0
        return json.dumps({d: days[d] for d in sorted(days)[-3:]})


async def _wait(every_s: float, lag: Lag) -> None:
    """`every_s` of sleep, in steps of about a second that show how late the loop comes back to them."""
    clock = asyncio.get_running_loop().time
    steps = max(1, round(every_s / LAG_TICK_S))
    for _ in range(steps):
        before = clock()
        await asyncio.sleep(every_s / steps)
        lag.add(clock() - before - every_s / steps)


async def _database(db: Database, every_s: float) -> None:
    lag = Lag()
    while True:
        await _wait(every_s, lag)
        try:
            at = datetime.now(UTC).isoformat()
            async with db.write() as c:
                await c.execute(
                    "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'alive')"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (PROBE_KEY, at, at),
                )
                cur = await c.execute("SELECT value FROM hub_state WHERE key=?", (LAG_KEY,))
                row = await cur.fetchone()
                await c.execute(
                    "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'alive')"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (LAG_KEY, lag.taken(row[0] if row else None, timefmt.ymd(at)), at),
                )
                cur = await c.execute("SELECT value FROM hub_state WHERE key=?", (SLOW_KEY,))
                row = await cur.fetchone()
                await _put(c, SLOW_KEY, db.slow.taken(row[0] if row else None, timefmt.ymd(at)), at)
            beat()
        except Exception as e:  # noqa: BLE001  the next pass tries again
            log.error("the database cannot be written: %s", type(e).__name__)


async def _put(c: Any, key: str, value: str, at: str) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'alive')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, at),
    )


async def note_start(db: Database, db_path: str, now: float | None = None) -> float | None:
    """Called once, when the hub is ready: seconds since ops/supervise.py noted the start of this service (run/hub.starts).
    Nothing is noted for a hub started another way. Never stops a start."""
    folder = Path(db_path).parent
    if folder.name != "hub":
        return None
    now = time.time() if now is None else now
    try:
        took = now - float(json.loads((folder.parent / "run" / "hub.starts").read_text())[-1]["at"])
        if not 0 <= took <= START_WINDOW_S:
            return None
        at = datetime.fromtimestamp(now, UTC).isoformat()
        day = timefmt.ymd(at)
        async with db.write() as c:
            cur = await c.execute("SELECT value FROM hub_state WHERE key=?", (START_KEY,))
            row = await cur.fetchone()
            days = dict(json.loads(row[0])) if row else {}
            had = days.get(day) or {"n": 0, "longest_s": 0}
            days[day] = {"n": had["n"] + 1, "longest_s": max(had["longest_s"], round(took, 1))}
            await _put(c, START_KEY, json.dumps({d: days[d] for d in sorted(days)[-3:]}), at)
        return took
    except Exception as e:  # noqa: BLE001  a number for the daily line is never worth a start
        log.warning("the start time was not noted: %s", type(e).__name__)
        return None


async def _disk(folder: Path, every_s: float) -> None:
    mine = _PART.get()
    while True:
        short = False
        try:
            free = (await asyncio.to_thread(shutil.disk_usage, folder)).free
            short = free < MIN_FREE
            if not short:
                beat()
            else:
                log.error("only %d MB free on the hub's disk", free // 1024**2)
        except OSError as e:
            log.error("the hub's disk cannot be read: %s", type(e).__name__)
        if mine is not None:
            mine.short = short
        await asyncio.sleep(every_s)


def start_ground(db: Database, folder: Path, every_s: float = PROBE_S) -> list[asyncio.Task[None]]:
    return [
        start("database writes", PROBE_LIMIT_S, _database(db, every_s)),
        start("free disk space (under 2 GB)", PROBE_LIMIT_S, _disk(folder, every_s), repair="disk"),
    ]
