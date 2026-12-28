"""SELFTEST-SPLIT (+ CONNECTOR-RENAME): a machine that stops reporting is told to Ayman at once, not at the next 10:30 self-test.

Each sweep tick (the teams sweep, every 60 s) looks at every host's `last_report_at`. A host quiet for more than SILENT_S (60 min) is
BROKEN: ONE notice to Ayman (interrupts) and ONE fixed line in #ops, remembered in hub_state (`machine_silent:<host>` = when it was
told). When the host reports again, ONE recovery notice and line, and the memory is cleared. Nothing repeats while it stays down. A
host that was already quiet for more than RETIRED_S (7 days) the first time it is seen is retired, not alerted. Fixed texts only: the
host name and the time are the only variable parts, never anything from a report body."""

from __future__ import annotations

import json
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
SERVICE_KEY = "service_down:"
SERVICE_DOWN_S = 300.0  # a core service down for longer than this is told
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


async def sweep_services(db: Any, state: Any, at: datetime | None = None) -> None:
    """The supervisors say which of their machine's core LaunchAgents are not running (metrics.services.down). One that stays down for
    more than 5 minutes is told ONCE per incident (owner notice naming the services, one fixed #ops line, grouped per machine), and once
    when it runs again. A blip shorter than 5 minutes says nothing. A machine that is not reporting is the machine alert's business, not
    this one's. Nothing is restarted here: it only tells."""
    at = at or datetime.now(UTC)
    if (at - _started).total_seconds() < GRACE_S:
        return
    notifier = getattr(state, "notifier", None)
    names = dict(KNOWN)
    for row in await db.fetchall("SELECT host, last_report_at, metrics FROM machines"):
        host = row["host"]
        if _age_s(row["last_report_at"], at) > DOWN_S:
            continue  # not reporting: the silent-machine alert covers it, the last list is old news
        try:
            svc = (json.loads(row["metrics"] or "{}") or {}).get("services")
        except ValueError:
            continue
        if not isinstance(svc, dict) or not isinstance(svc.get("down"), list):
            continue  # this supervisor does not report services (yet)
        down = {d for d in svc["down"] if isinstance(d, str)}
        kept = {
            r["key"][len(SERVICE_KEY + host) + 1 :]: r["value"]
            for r in await db.fetchall(
                "SELECT key, value FROM hub_state WHERE key LIKE ?", (f"{SERVICE_KEY}{host}:%",)
            )
        }
        due, back, gone = [], [], []
        for name in sorted(down):
            if name not in kept:
                await _set(db, f"{SERVICE_KEY}{host}:{name}", f"seen:{at.timestamp()}")
            elif (
                kept[name].startswith("seen:")
                and at.timestamp() - float(kept[name][5:]) > SERVICE_DOWN_S
            ):
                due.append(name)
        for name, val in kept.items():
            if name in down:
                continue
            (back if val.startswith("told:") else gone).append(
                name
            )  # a blip told nobody: nothing to recover
        label = names.get(host, host)
        if due:  # told first, remembered after: a failed notice is retried next tick, a sent one never repeats
            await _tell(db, notifier, host, "service_down",
                        f"On {label}, {', '.join(due)} {'has' if len(due) == 1 else 'have'} not been running for over 5 minutes.", due)  # fmt: skip
            for name in due:
                await _set(db, f"{SERVICE_KEY}{host}:{name}", f"told:{at.timestamp()}")
        if back:
            await _tell(db, notifier, host, "service_recovered",
                        f"On {label}, {', '.join(back)} {'is' if len(back) == 1 else 'are'} running again.", back)  # fmt: skip
        for name in [*back, *gone]:
            await _delete(db, f"{SERVICE_KEY}{host}:{name}")


async def _set(db: Any, key: str, value: str) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?, 'vitals')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now()),
        )


async def _delete(db: Any, key: str) -> None:
    async with db.write() as c:
        await c.execute("DELETE FROM hub_state WHERE key=?", (key,))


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


async def _tell(
    db: Any, notifier: Any, host: str, alert: str, text: str, what: list[str] | None = None
) -> None:
    # one event, one subject: down and recovered share it; services by name, so another one going down is another event
    subject = ":".join([alert.split("_")[0], host, *([",".join(what)] if what else [])])
    await system_posts.notify_owner(
        db, notifier, text, {"alert": alert, "host": host},
        cls=attention.INTERRUPT if alert in ("machine_silent", "service_down") else attention.REPORT,
        subject=subject, source=attention.HUB,
    )  # fmt: skip
    seq = None
    async with db.write() as c:
        seq = await system_posts.insert_shared(c, alert, told_owner=subject)
    await system_posts.published(notifier, system_posts.OPS_ROOM, seq)
