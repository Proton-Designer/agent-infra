"""SELFTEST-SPLIT: a machine that stops reporting is told to Ayman at once, not at the next 10:30 self-test.

Each sweep tick (the teams sweep, every 60 s) looks at every host's `last_report_at`. A host quiet for more than SILENT_S (60 min) is
BROKEN: ONE notice to Ayman (interrupts) and ONE fixed line in #ops, remembered in hub_state (`machine_silent:<host>` = when it was
told). When the host reports again, ONE recovery notice and line, and the memory is cleared. Nothing repeats while it stays down. A
host that was already quiet for more than RETIRED_S (7 days) the first time it is seen is retired, not alerted. Fixed texts only: the
host name and the time are the only variable parts, never anything from a report body."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from hub.db.util import now
from hub.machines.service import DOWN_S, KNOWN, _age_s
from hub.messages import attention, system_posts

log = logging.getLogger("hub.machines.vitals")
SILENT_S = 3600.0
RETIRED_S = 7 * 86400.0
KEY = "machine_silent:"
RETIRED = "retired"
GRACE_S = 180.0  # after the hub itself starts: the supervisors have not had time to report yet (the hub may have been down)
_started = datetime.now(UTC)


async def sweep(db: Any, state: Any, at: datetime | None = None) -> None:
    at = at or datetime.now(UTC)
    if (at - _started).total_seconds() < GRACE_S:
        return
    notifier = getattr(state, "notifier", None)
    names = dict(KNOWN)
    for row in await db.fetchall("SELECT host, last_report_at FROM machines"):
        host, last = row["host"], row["last_report_at"]
        age = _age_s(last, at)
        mem = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (KEY + host,))
        label = names.get(host, host)
        if mem is None and age > RETIRED_S:
            await _remember(db, host, RETIRED)  # long gone before we looked: not an incident
        elif mem is None and age > SILENT_S:
            await _tell(db, notifier, host, "machine_silent",
                        f"{label} has sent no health report for {int(age // 60)} minutes (last: {last}). It is off, asleep or unreachable.")  # fmt: skip
            await _remember(
                db, host, last
            )  # only after the notice went out: a failed one is tried again next tick, a sent one never twice
        elif mem is not None and mem["value"] != RETIRED and age <= DOWN_S:
            await _tell(db, notifier, host, "machine_recovered", f"{label} is reporting again.")
            await _forget(db, host)  # forgotten only once the recovery was told
        elif mem is not None and mem["value"] == RETIRED and age <= DOWN_S:
            await _forget(db, host)


async def _forget(db: Any, host: str) -> None:
    async with db.write() as c:
        await c.execute("DELETE FROM hub_state WHERE key=?", (KEY + host,))


async def _remember(db: Any, host: str, value: str) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?, 'vitals')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (KEY + host, value, now()),
        )


async def _tell(db: Any, notifier: Any, host: str, alert: str, text: str) -> None:
    await system_posts.notify_owner(
        db, notifier, text, {"alert": alert, "host": host},
        cls=attention.INTERRUPT if alert == "machine_silent" else attention.REPORT,
        subject=f"silent:{host}", source=attention.HUB,
    )  # fmt: skip
    seq = None
    async with db.write() as c:
        seq = await system_posts.insert_shared(c, alert)
    await system_posts.published(notifier, system_posts.OPS_ROOM, seq)
