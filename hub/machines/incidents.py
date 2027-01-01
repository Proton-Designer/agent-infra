"""WHAT REPEATS OPENS A CARD (phase 7). Read: the list of what went wrong (`<data>/run/incidents.jsonl`, ops/incidents.py) and the
notes of the scheduled jobs (`<data>/run/jobs/`, ops/job.py). Decided (`wanted`, pure): what came back often enough for a person
to look. Done: with HUB_INCIDENT_CARDS=on a card for the hub's own team; else only "would open: <title>" on the System page.

- the same fault 3 times in 7 days, or a scheduled job with no good end for 3 days past its time;
- one card per fault; closed and it comes back: a new card that names the old one;
- at most 3 cards a day, and one more that lists what did not fit.

Every word on a card is one of this file's or a fixed name: never the output of a program."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub import alive, clockguard
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.console.dod import _data_dir
from hub.db.conn import Database
from hub.rooms.errors import HubError

log = logging.getLogger("hub.incidents")

TEAM = "agent-hub"
WEEK, LATE = timedelta(days=7), timedelta(days=3)
TIMES, A_DAY = 3, 3
MANY = "many"  # the key of the card that collects what did not fit into a day
PREFIX = "Comes back: "
HUB = AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")
# the keeper's notes about a step it has taken or given up: the step has its own line, so these are not another fault
FOLLOW_UPS = frozenset(
    {"it answers again", "healthy for 30 minutes", "it broke again soon after a repair",
     "the repair did not help", "it did not stop when asked"}
)  # fmt: skip
SAID = {
    "term": "the keeper restarted it",
    "load": "the keeper loaded it again",
    "said so": "a fault that a restart cannot cure",
    "gave up": "the keeper gave up repairing it",
    "started it again": "it was started again",
}
JOB_SAID = frozenset({"it ended with an error", "a run of it did not come to its end"})
WHERE = "The list is run/incidents.jsonl in the data folder; the logs are in ~/Library/Logs/agent-infra."


@dataclass(frozen=True)
class Want:
    key: str
    title: str
    body: str


def counted(line: dict) -> bool:
    """Something happened: not what the keeper would have done in practice, not a note about a step already listed."""
    did, what = str(line.get("did") or ""), str(line.get("what") or "")
    return not (did.startswith("would") or did.endswith("did not work") or what in FOLLOW_UPS)


def _at(text: Any) -> datetime | None:
    try:
        got = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return got if got.tzinfo else got.replace(tzinfo=UTC)


def _name(text: str) -> str:
    """A service or job name as the list has it, and nothing else that could ride along."""
    return "".join(c for c in text if c.isalnum() or c in "-_")[:24] or "something"


def title_of(key: str) -> str:
    head, _, fault = key.partition(":")
    if head == "job":
        name, _, late = fault.partition(":")
        end = "has not run to its end" if late else "keeps failing"
        return f"{PREFIX}the {_name(name)} job {end}"[:60]
    end = {"left-over": "leaves an old copy running"}.get(fault, "had to be repaired")
    return f"{PREFIX}{_name(head)} {end}"[:60]


def _said(line: dict) -> str:
    by = line.get("by")
    if by == "job":
        return line["what"] if line.get("what") in JOB_SAID else "a run failed"
    if by == "supervise":
        return "an older copy was still running at a new start"
    return SAID.get(str(line.get("did")), "a repair")


def _when(t: datetime) -> str:
    return t.strftime("%d %b %H:%M UTC")


def wanted(lines: Iterable[dict], jobs: Iterable[dict], after: dict[str, datetime], now: datetime) -> list[Want]:  # fmt: skip
    """What deserves a card now. `after`: per key, when its last card was closed; only what happened since counts."""
    by_key: dict[str, list[tuple[datetime, dict]]] = {}
    for line in lines:
        at, key = _at(line.get("at")), str(line.get("key") or "")
        if at is None or not key or not counted(line):
            continue
        if at > max(now - WEEK, after.get(key, now - WEEK)):
            by_key.setdefault(key, []).append((at, line))
    out = []
    for key, got in sorted(by_key.items()):
        if len(got) < TIMES:
            continue
        got.sort(key=lambda x: x[0])
        last = "\n".join(f"- {_when(at)}: {_said(line)}" for at, line in got[-5:])
        body = f"{len(got)} times in the last 7 days. The last ones:\n{last}\n\n{WHERE}"
        out.append(Want(key, title_of(key), body))
    for job in jobs:
        every, ref = job.get("every_s"), job.get("good") or job.get("first")
        if not isinstance(every, int | float) or not isinstance(ref, int | float):
            continue
        key = f"job:{_name(str(job.get('name')))}:overdue"
        since = datetime.fromtimestamp(ref, UTC)
        # after its card was closed the three days start again
        start = max(since, after.get(key, since))
        if now - start <= timedelta(seconds=every * 4 / 3) + LATE:
            continue
        ran = "come to a good end" if job.get("good") else "come to a good end yet, first"
        body = f"The job has not {ran} since {_when(since)}; it is meant to every {every / 3600:g} hours.\n\n{WHERE}"
        out.append(Want(key, title_of(key), body))
    return out


def read_lines(run: Path) -> list[dict]:
    try:
        text = (run / "incidents.jsonl").read_text(errors="replace")
    except OSError:
        return []
    out = []
    for raw in text.splitlines():
        try:
            got = json.loads(raw)
        except ValueError:
            continue
        if isinstance(got, dict):
            out.append(got)
    return out


def read_jobs(run: Path) -> list[dict]:
    out = []
    for path in sorted((run / "jobs").glob("*.json")):
        try:
            got = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(got, dict):
            out.append(got)
    return out


async def _rows(db: Database) -> dict[str, Any]:
    return {r["key"]: r for r in await db.fetchall("SELECT * FROM incident_cards")}


async def _closed(db: Database, task_id: str) -> bool:
    task = await db.fetchone("SELECT state FROM tasks WHERE message_id=?", (task_id,))
    return task is None or task["state"] in ("completed", "canceled", "failed")


async def _keep(db: Database, want: Want, task_id: str | None, at: str) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO incident_cards(key, title, task_id, opened_at, closed_at) VALUES (?,?,?,?,NULL)"
            " ON CONFLICT(key) DO UPDATE SET title=excluded.title, task_id=excluded.task_id,"
            " opened_at=excluded.opened_at, closed_at=NULL",
            (want.key, want.title, task_id, at),
        )


async def _close(db: Database, key: str, at: str) -> None:
    async with db.write() as c:
        await c.execute("UPDATE incident_cards SET closed_at=? WHERE key=?", (at, key))


async def _open(db: Database, state: Any, want: Want, before: str | None) -> str | None:
    """The card's id, or None when it could not be made (no such team): tried again at the next look."""
    from hub.teams import pipeline

    team = await db.fetchone("SELECT lead_agent_id FROM teams WHERE id=?", (TEAM,))
    body = want.body + (f"\n\nThe card before this one: {before}" if before else "")
    try:
        made = await pipeline.add_task(db, state, HUB, TEAM, want.title, body, assignee=team["lead_agent_id"] if team else None)  # fmt: skip
    except HubError as e:
        log.warning("no card for what repeats: %s", str(e.detail)[:200])
        return None
    return made["id"]


async def look(db: Database, state: Any, at: datetime | None = None) -> None:
    """One pass."""
    if await clockguard.holds():  # a clock that jumped makes every job look late
        return
    at = at or datetime.now(UTC)
    stamp = at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    on = state.settings.incident_cards == "on"
    run = _data_dir(state.settings) / "run"
    lines, jobs = await asyncio.to_thread(lambda: (read_lines(run), read_jobs(run)))
    rows = await _rows(db)
    open_, after = set(), {}
    for key, row in rows.items():
        if row["closed_at"] is not None:
            if closed := _at(row["closed_at"]):
                after[key] = closed
        elif row["task_id"] is None:
            if not on:  # switched on, what it would have opened is opened
                open_.add(key)
        elif await _closed(db, row["task_id"]):
            await _close(db, key, stamp)
            after[key] = at
        else:
            open_.add(key)
    want = wanted(lines, jobs, after, at)
    if not on:  # a "would open" whose reason is gone is taken off the page
        still = {w.key for w in want} | {MANY}
        for key in open_ - still:
            if rows[key]["task_id"] is None:
                await _close(db, key, stamp)
    new = [w for w in want if w.key not in open_]
    today = stamp[:10]
    used = sum(1 for k, r in rows.items() if k != MANY and r["opened_at"][:10] == today)
    room = max(0, A_DAY - used)
    opened, rest = new[:room], new[room:]
    if rest and MANY not in open_:
        listed = "\n".join(f"- {w.title}" for w in rest[:40])
        body = f"More came back today than get a card of their own:\n{listed}\n\n{WHERE}"
        opened = [*opened, Want(MANY, f"{PREFIX}more than a day's cards", body)]
    for w in opened:
        before = rows[w.key]["task_id"] if w.key in rows else None
        if not on:
            await _keep(db, w, None, stamp)
            log.info("would open: %s", w.title)
        elif task_id := await _open(db, state, w, before):
            await _keep(db, w, task_id, stamp)


async def would_open(db: Database) -> list[str]:
    """For the System page, in practice: the titles."""
    rows = await db.fetchall(
        "SELECT title FROM incident_cards WHERE task_id IS NULL AND closed_at IS NULL ORDER BY opened_at, key"
    )
    return [r["title"] for r in rows]


async def loop(db: Database, state: Any, every_s: float = 300.0) -> None:
    while True:
        try:
            await look(db, state)
            alive.beat()
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("the look at what repeats failed")
        await asyncio.sleep(every_s)
