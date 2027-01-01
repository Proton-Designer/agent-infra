"""The clock jumped: for a day nothing is deleted, archived or expired (phase 5, J5). Every age in the hub is read from the wall
clock, so a Mac whose clock leaps forward finds everything long overdue, and what is deleted does not come back.

The wall clock is held against one that runs on through the Mac's sleep and that nobody can set. More than JUMP_S between them:
a hold of HOLD_S, and one notice. Every loop that deletes, archives or expires asks `holds()` before that step; the guard only
ever holds back, it does nothing of its own. Its state is one row of hub_state, so a restart neither lifts a hold nor hides a
jump made while the hub was down (on the same boot of the Mac). `hub clock-ok` lifts a hold."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from hub.db.conn import Database
from hub.messages import attention, system_posts
from ops import supervise

log = logging.getLogger("hub.clock")

KEY = "clock_hold"  # hub_state: {wall, steady, boot, left, jump, told}: both clocks at the last look, the seconds still to hold
JUMP_S = 600
HOLD_S = 24 * 3600
SAVE_EVERY_S = 60


def steady() -> float:
    """Seconds that count the Mac's sleep and that no change of the time moves."""
    clock = getattr(time, "CLOCK_BOOTTIME", None) or time.CLOCK_MONOTONIC_RAW
    return time.clock_gettime(clock)


class Guard:
    def __init__(
        self,
        db: Database,
        notifier: Any = None,
        *,
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = steady,
        boot: str | None = None,
    ) -> None:
        self.db, self.notifier, self.wall, self.mono = db, notifier, wall, mono
        self.boot = supervise.boot_session() if boot is None else boot
        self.seen: tuple[float, float] | None = None  # (wall, steady) at the last look
        self.left = 0.0
        self.saved = 0.0
        self.jump, self.told = (
            0.0,
            True,
        )  # the jump this hold is for, and whether its notice went out
        self._lock = asyncio.Lock()

    async def holds(self) -> bool:
        async with self._lock:
            now, up = self.wall(), self.mono()
            if self.seen is None:
                await self._load(now, up)
            assert self.seen is not None
            wall_then, up_then = self.seen
            jump = (now - wall_then) - (up - up_then)
            if self.left and (await self._row()).get("left") == 0:
                self.left = 0.0  # `hub clock-ok` said the time is right
            self.left = max(0.0, self.left - max(0.0, up - up_then))
            self.seen = (now, up)
            if abs(jump) > JUMP_S:
                if not self.left:  # one notice for one hold
                    self.jump, self.told = jump, False
                self.left = HOLD_S
                await self._save(up)
                log.error("the clock jumped by %d s: nothing is deleted or expired for a day", jump)
            elif self.left or up - self.saved >= SAVE_EVERY_S:
                await self._save(up)
            if self.left and not self.told:
                try:
                    await self._tell(self.jump)
                    self.told = True
                    await self._save(up)
                except Exception:  # noqa: BLE001  the hold stands; the notice is tried at the next look
                    log.exception("the notice of a jumped clock could not be sent")
            return self.left > 0

    async def _row(self) -> dict[str, Any]:
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (KEY,))
        try:
            got = json.loads(row["value"]) if row else {}
        except ValueError:
            got = {}
        return got if isinstance(got, dict) else {}

    async def _load(self, now: float, up: float) -> None:
        row = await self._row()
        self.seen = (now, up)
        left, then = row.get("left"), (row.get("wall"), row.get("steady"))
        if isinstance(left, int | float):
            self.left = float(left)
        if isinstance(row.get("jump"), int | float):
            self.jump, self.told = float(row["jump"]), row.get("told") is not False
        # another boot's steady clock says nothing about this one's
        if (
            self.boot
            and row.get("boot") == self.boot
            and all(isinstance(x, int | float) for x in then)
        ):
            self.seen = (float(then[0]), float(then[1]))  # type: ignore[arg-type]

    async def _save(self, up: float) -> None:
        assert self.seen is not None
        value = {"wall": self.seen[0], "steady": self.seen[1], "boot": self.boot, "left": self.left,
                 "jump": self.jump, "told": self.told}  # fmt: skip
        async with self.db.write() as c:
            await write(c, value)
        self.saved = up

    async def _tell(self, jump: float) -> None:
        way = "forward" if jump > 0 else "back"
        text = (
            f"The clock of the hub's machine jumped {way} by {abs(jump) / 3600:.1f} hours. For 24 hours nothing is deleted, "
            "archived or expired. When the time is right and you want that to start again sooner: scripts/prod.sh hub clock-ok"
        )
        async with self.db.write() as c:
            seq = await system_posts.dispatch_owner(
                c, text, {"alert": "clock-jump"}, cls=attention.INTERRUPT
            )
        await system_posts.published(self.notifier, system_posts.OWNER_ROOM, seq)


async def write(c: Any, value: dict[str, Any]) -> None:
    at = datetime.now(UTC).isoformat()
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'clock')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (KEY, json.dumps(value), at),
    )


async def lift(db: Database) -> bool:
    """The owner says the time is right. False when nothing was held."""
    guard = Guard(db, boot="")
    row = await guard._row()
    if not row.get("left"):
        return False
    async with db.write() as c:
        await write(c, {**row, "left": 0})
    return True


# which hub the running code belongs to: a task inherits it from where it was started (as hub/alive.py does)
_GUARD: ContextVar[Guard | None] = ContextVar("clock_guard", default=None)


def open_hub(db: Database, notifier: Any = None) -> Guard:
    """The hub's lifespan calls it before it starts anything."""
    guard = Guard(db, notifier)
    _GUARD.set(guard)
    return guard


async def holds() -> bool:
    """Is anything to be kept that would otherwise go? Outside a hub (a test, the CLI, a request): no."""
    guard = _GUARD.get()
    return guard is not None and await guard.holds()
