"""Periodic check that only the public app is funnelled (ADR 0010, TASK-032 review S2).

`scripts/tailscale-expose.sh check` is run every HUB_EXPOSURE_CHECK_INTERVAL_S (default 6 h; 0 off;
only when the public endpoint is enabled). A failure posts ONE system message to #ops (repeated at
most once a day while it lasts) and a single "recovered" message when it ends, so a later hand-made
`tailscale funnel` is noticed within hours instead of whenever someone runs `prod.sh status`.
The text is generic on purpose (no host names, ports or paths): #ops is read by every hub agent."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub.db.conn import Database
from hub.db.util import new_id, now

log = logging.getLogger("hub.public.exposure")

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "tailscale-expose.sh"
FIRST_DELAY_S = 60.0
REPEAT_S = 86400.0
CHECK_TIMEOUT_S = 30.0
FAILED_TEXT = (
    "Public exposure check FAILED: something other than the public app may be published on the "
    "internet. Run `scripts/tailscale-expose.sh check` on the Mini and fix it."
)
RECOVERED_TEXT = "Public exposure check recovered: only the public app is published again."

Runner = Callable[[], Awaitable[bool]]


async def run_script(
    script: Path = SCRIPT,
    timeout_s: float = CHECK_TIMEOUT_S,
    extra_env: dict[str, str] | None = None,
) -> bool:
    """True when the check exits 0 (only the public app, or nothing, is published). Anything else,
    including a script that cannot run or hangs, counts as a failure (fail closed)."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TAILSCALE_BIN") if k in os.environ}
    env.update(extra_env or {})  # tests only
    try:
        proc = await asyncio.create_subprocess_exec(
            str(script),
            "check",
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        return await asyncio.wait_for(proc.wait(), timeout_s) == 0
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False


class ExposureWatch:
    def __init__(
        self,
        db: Database,
        runner: Runner = run_script,
        clock: Callable[[], float] = time.monotonic,
        repeat_s: float = REPEAT_S,
        notifier: Any = None,
    ) -> None:
        self.db, self.runner, self.clock, self.repeat_s = db, runner, clock, repeat_s
        self.notifier = (
            notifier  # publish after the insert: the ntfy ping and live stream hang off it
        )
        self._failing = False
        self.last_ok: bool | None = (
            None  # None until the first check ran (the Control Center shows it)
        )
        self.last_at: str | None = None
        self._last_alert: float | None = None

    async def tick(self) -> bool:
        try:
            ok = await self.runner()
        except Exception:  # a broken check is a failed check
            ok = False
        self.last_ok, self.last_at = ok, now()
        if not ok:
            t = self.clock()
            if self._last_alert is None or t - self._last_alert >= self.repeat_s:
                self._last_alert = t
                await self._post(FAILED_TEXT, "public_exposure_failed")
            self._failing = True
        elif self._failing:
            self._failing, self._last_alert = False, None
            await self._post(RECOVERED_TEXT, "public_exposure_recovered")
        return ok

    async def _post(self, text: str, alert: str) -> None:
        seq = None
        try:
            async with self.db.write() as c:
                async with c.execute("SELECT retention_days FROM rooms WHERE id='room-ops'") as cur:
                    ops = await cur.fetchone()
                expires = (
                    (datetime.now(UTC) + timedelta(days=ops["retention_days"] if ops else 90))
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z")
                )
                cur = await c.execute(
                    "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at, "
                    "expires_at) VALUES (?, 'room-ops', 'system', 'system', ?, ?, ?, ?)",
                    (new_id(), text, json.dumps({"alert": alert}), now(), expires),
                )
                seq = cur.lastrowid
        except Exception:  # an alert must never take the hub down
            log.warning("exposure alert not posted", exc_info=False)
            return
        if self.notifier is not None and seq is not None:
            with contextlib.suppress(Exception):  # after the commit: the row is already there
                await self.notifier.publish("room-ops", seq, [])

    async def run(self, interval_s: float, first_delay_s: float = FIRST_DELAY_S) -> None:
        await asyncio.sleep(first_delay_s)
        while True:
            with contextlib.suppress(Exception):
                if not await self.tick():
                    log.error("public exposure check FAILED")
            await asyncio.sleep(interval_s)


def start_exposure_watch(app: Any) -> asyncio.Task[None] | None:
    s = app.state.settings
    if not s.public_enabled or s.exposure_check_interval_s <= 0 or not SCRIPT.exists():
        return None
    watch = ExposureWatch(app.state.db, notifier=app.state.notifier)
    app.state.exposure_watch = watch
    return asyncio.create_task(watch.run(float(s.exposure_check_interval_s)))
