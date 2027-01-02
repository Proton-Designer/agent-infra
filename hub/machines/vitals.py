"""SELFTEST-SPLIT (+ CONNECTOR-RENAME): an always-on machine that stops reporting is told to Ayman at once, not at the next 10:30
self-test.

Each sweep tick (the teams sweep, every 60 s) looks at every host's `last_report_at`. An always-on host (service.ALWAYS_ON) quiet for
more than SILENT_S (5 min; an hour in quiet hours) is BROKEN: ONE notice to Ayman (interrupts) and ONE line in #ops that names it, remembered in hub_state
(`machine_silent:<host>` = when it was told). When the host reports again, ONE recovery notice and line, and the memory is cleared.
While it lasts it is a line in the daily digest (`still_on`), never another push. A host that was already quiet for more than
RETIRED_S (7 days) the first time it is seen is retired, not alerted. Any other machine may sleep: nothing is told here, the page
shows the state, and what waits for an agent on it is told by the unread alarm, which then names the machine.
Fixed texts only: the host name and the time are the only variable parts, never anything from a report body.

`gap`: the hub cannot say that it is off, so it says afterwards that it was."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.console import timefmt
from hub.db.util import now
from hub.machines import service
from hub.machines.service import DOWN_S, KNOWN, _age_s
from hub.messages import attention, system_posts

log = logging.getLogger("hub.machines.vitals")
SILENT_S = 300.0
SILENT_NIGHT_S = (
    3600.0  # in Ayman's quiet hours: this alarm rings then too, so a short silence waits
)
RETIRED_S = 7 * 86400.0
KEY = "machine_silent:"
RETIRED = "retired"
SERVICE_KEY = "service_down:"
SERVICE_DOWN_S = 300.0  # a core service down for longer than this is told
GRACE_S = 180.0  # after the hub itself starts: the supervisors have not had time to report yet (the hub may have been down)
_started = datetime.now(UTC)
SWEPT_KEY = "vitals_swept"  # when the hub last looked: the only trace of the hub's own absence
GAP_S = 300.0


def back_since() -> datetime:
    """When the hub was last back at work: its start, or the end of the last time it was away."""
    return _started


async def gap(db: Any, state: Any, at: datetime | None = None) -> None:
    """Runs before each sweep. The last look was more than GAP_S ago: the hub was off, or its machine slept. One #ops line says from
    when to when (no push: it is over), and the supervisors get the same time to report as after a start."""
    global _started
    at = at or datetime.now(UTC)
    seq = None
    async with db.write() as c:
        row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (SWEPT_KEY,))
        last = datetime.fromisoformat(row["value"]) if row else at
        back = (
            _started if last < _started <= at else at
        )  # a start: it was back before this first look
        if back - last > timedelta(seconds=GAP_S):
            seq = await system_posts.insert_shared(c, "hub_away", span=(last, back))
            _started = back
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?, 'vitals')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (SWEPT_KEY, at.isoformat(), now()),
        )
    await system_posts.published(getattr(state, "notifier", None), system_posts.OPS_ROOM, seq)


async def sweep(db: Any, state: Any, at: datetime | None = None) -> None:
    at = at or datetime.now(UTC)
    if (at - _started).total_seconds() < GRACE_S:
        return
    notifier = getattr(state, "notifier", None)
    names = dict(KNOWN)
    night = attention.ON and attention.quiet_until(at) is not None
    silent_s = SILENT_NIGHT_S if night else SILENT_S
    for row in await db.fetchall("SELECT host, last_report_at FROM machines"):
        host, last = row["host"], row["last_report_at"]
        age = _age_s(last, at)
        mem = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (KEY + host,))
        label = names.get(host, host)
        if host not in service.ALWAYS_ON:  # it may sleep: nothing to tell, now or when it is back
            if mem is not None:
                await _forget(db, host)
            continue
        if mem is None and age > RETIRED_S:
            await _remember(db, host, RETIRED)  # long gone before we looked: not an incident
        elif mem is None and age > silent_s:
            why = (
                "The machine itself is up, this hub runs on it: its team supervisor is not reporting, so nothing starts or"
                " restarts agents there."
                if host == service.OWN
                else "It is meant to be always on: it is off, asleep or unreachable."
            )
            text = f"{label} has sent no health report for {int(age // 60)} minutes (last: {last}). {why}"
            await _tell(db, notifier, host, "machine_silent", text)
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


async def still_on(db: Any, at: datetime | None = None) -> str:
    """The daily digest's line for what was told once and has not ended: silent always-on machines, services down, overload."""
    at = at or datetime.now(UTC)
    names, out = dict(KNOWN), []
    kept = {
        r["key"]: r["value"]
        for r in await db.fetchall(
            "SELECT key, value FROM hub_state WHERE substr(key,1,?)=? OR substr(key,1,?)=? ORDER BY key",
            (len(KEY), KEY, len(SERVICE_KEY), SERVICE_KEY),
        )
    }
    for row in await db.fetchall(
        "SELECT host, last_report_at, metrics FROM machines ORDER BY host"
    ):
        host, last = row["host"], row["last_report_at"]
        label = names.get(host, host)
        if kept.get(KEY + host, RETIRED) != RETIRED:
            out.append(f"{label} silent since {timefmt.w12(last)}")
        if _age_s(last, at) > DOWN_S:
            continue  # what it said last is old news
        mine = f"{SERVICE_KEY}{host}:"
        down = [
            k[len(mine) :] for k, v in kept.items() if k.startswith(mine) and v.startswith("told:")
        ]
        if down:
            out.append(f"{', '.join(down)} down on {label}")
        metrics = json.loads(row["metrics"] or "{}")
        if metrics.get("alert"):
            out.append(f"{label} overloaded since {timefmt.w12(metrics.get('alert_told'))}")
    return f"Still going on: {'; '.join(out)}." if out else ""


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
        subject=subject, source=service.alarm_source(host),
    )  # fmt: skip
    seq = None
    async with db.write() as c:
        seq = await system_posts.insert_shared(c, alert, told_owner=subject, host=host)
    await system_posts.published(notifier, system_posts.OPS_ROOM, seq)
