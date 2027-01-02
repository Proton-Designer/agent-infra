"""WHAT REPEATS OPENS A CARD (phase 7). Read: the list of what went wrong (`<data>/run/incidents.jsonl`, ops/incidents.py) and the
notes of the scheduled jobs (`<data>/run/jobs/`, ops/job.py). Decided (`wanted`, pure): what came back often enough for a person
to look. Done: with HUB_INCIDENT_CARDS=on a card for the hub's own team; else only "would open: <title>" on the System page.

- the same fault 3 times in 7 days, a scheduled job with no good end for 3 days past its time, or a self-test line red
  3 nights running (a line that is parked, hub_state `parked:<line>`, excepted);
- one card per fault; closed and it comes back: a new card that names the old one;
- at most 3 cards a day, and one more that lists what did not fit.

Every word on a card is one of this file's or a fixed name: never the output of a program."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from hub import alive, clockguard
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.console import speed, timefmt
from hub.console.dod import _ITEM, _SELFTEST, _data_dir
from hub.db.conn import Database
from hub.machines.worse import worse
from hub.rooms.errors import HubError

log = logging.getLogger("hub.incidents")

TEAM = "agent-hub"
WEEK, LATE = timedelta(days=7), timedelta(days=3)
TIMES, A_DAY = 3, 3
NIGHTS, NIGHTS_SPAN, FRESH = (
    3,
    timedelta(days=4),
    timedelta(days=2),
)  # three nights running, one missed night allowed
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
    if head == "selftest":
        return f"{PREFIX}the self-test line {_name(fault)} is red"[:60]
    if key == "probe:message":
        return f"{PREFIX}a test message does not arrive"
    if head == "job":
        name, _, late = fault.partition(":")
        end = "has not run to its end" if late else "keeps failing"
        return f"{PREFIX}the {_name(name)} job {end}"[:60]
    end = {"left-over": "leaves an old copy running"}.get(fault, "had to be repaired")
    return f"{PREFIX}{_name(head)} {end}"[:60]


def _said(line: dict) -> str:
    by = line.get("by")
    if by == "probe":
        return "a test message did not come back (signing in and ringing are not part of it)"
    if by == "job":
        return line["what"] if line.get("what") in JOB_SAID else "a run failed"
    if by == "supervise":
        return "an older copy was still running at a new start"
    return SAID.get(str(line.get("did")), "a repair")


def _after(line: dict) -> str:
    """The update it came within a day of, as ops/incidents.py wrote it down."""
    got = line.get("changed")
    if not isinstance(got, list) or not got or not all(isinstance(x, str) for x in got):
        return ""
    return f" (within a day of an update: {', '.join(x[:80] for x in got[:4])})"


def red_nights(posts: Iterable[tuple[str, str]], now: datetime) -> dict[str, list[date]]:
    """Per self-test line that is red three nights running: those nights. `posts`: (when, text) of the self-test's lines in #ops,
    oldest first. The last word of a day counts. A run the Mac slept through says nothing."""
    days: dict[str, dict[date, str]] = {}
    for when, body in posts:
        at = _at(when)
        if at is None or not _SELFTEST.match(body) or "ran during sleep" in body:
            continue
        for item, verdict in _ITEM.findall(body):
            days.setdefault(item, {})[at.date()] = verdict
    out = {}
    for item, by_day in days.items():
        last = sorted(by_day)[-NIGHTS:]
        if (
            len(last) == NIGHTS
            and all(by_day[d] == "FAIL" for d in last)
            and last[-1] - last[0] <= NIGHTS_SPAN
            and now.date() - last[-1] <= FRESH
        ):
            out[item] = last
    return out


def wanted(
    lines: Iterable[dict],
    jobs: Iterable[dict],
    after: dict[str, datetime],
    now: datetime,
    posts: Iterable[tuple[str, str]] = (),
    parked: frozenset[str] = frozenset(),
    measures: Iterable[dict] = (),
) -> list[Want]:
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
        last = "\n".join(
            f"- {timefmt.at12(at)}: {_said(line)}{_after(line)}" for at, line in got[-5:]
        )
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
        body = f"The job has not {ran} since {timefmt.at12(since)}; it is meant to every {every / 3600:g} hours.\n\n{WHERE}"
        out.append(Want(key, title_of(key), body))
    for item, nights in sorted(red_nights(posts, now).items()):
        key = f"selftest:{item}"
        if item in parked or (key in after and nights[0] <= after[key].date()):
            continue
        listed = ", ".join(timefmt.md12(d.isoformat()) for d in nights)
        body = f"Red in the daily self-test 3 nights running: {listed}. Its line is in #ops.\n\n{WHERE}"
        out.append(Want(key, title_of(key), body))
    for got in worse(measures, date.fromisoformat(timefmt.ymd(now.isoformat()))):
        key = f"worse:{got.key}"
        if (
            key in after and now - after[key] < WEEK
        ):  # closed: the numbers need a week to show the repair
            continue
        body = f"{got.said[:1].upper()}{got.said[1:]}, 3 days running.\n\nThe numbers are in measures.jsonl in the data folder and in System, Speed and size."
        out.append(Want(key, f"Got worse: {got.words}"[:60], body))
    return out


def _line(got: Any) -> bool:
    """A line as the writer makes it. Anything else is passed over: one odd line must not fail every look for 90 days."""
    return isinstance(got, dict) and all(isinstance(got.get(k), str) for k in ("at", "key", "what", "did", "by"))  # fmt: skip


def _job(got: Any) -> bool:
    """A job's note as ops/job.py writes it: a name, and numbers a date can be made of."""

    def number(x: Any, most: float) -> bool:
        return isinstance(x, int | float) and not isinstance(x, bool) and 0 < x < most

    return (
        isinstance(got, dict)
        and isinstance(got.get("name"), str)
        and number(got.get("every_s"), 400 * 86400)
        and all(got.get(k) is None or number(got[k], 4e9) for k in ("first", "good"))
    )


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def read_lines(run: Path) -> list[dict]:
    try:
        text = (run / "incidents.jsonl").read_text(errors="replace")
    except OSError:
        return []
    return [got for raw in text.splitlines() if _line(got := _json(raw))]


def read_jobs(run: Path) -> list[dict]:
    out = []
    for path in sorted((run / "jobs").glob("*.json")):
        try:
            got = _json(path.read_text(errors="replace"))
        except OSError:
            continue
        if _job(got):
            out.append(got)
    return out


async def parked(db: Database, now: datetime) -> frozenset[str]:
    """The self-test lines that are parked today (hub_state `parked:<line>`: {reason, since, until?})."""
    out = set()
    for r in await db.fetchall("SELECT key, value FROM hub_state WHERE key LIKE 'parked:%'"):
        try:
            got = json.loads(r["value"])
            until = got.get("until")
        except (ValueError, AttributeError):
            continue
        if not until or now.date().isoformat() < str(until):
            out.add(r["key"].removeprefix("parked:"))
    return frozenset(out)


async def _posts(db: Database, now: datetime) -> list[tuple[str, str]]:
    rows = await db.fetchall(
        "SELECT created_at, body FROM messages WHERE room_id='room-ops' AND sender_id='selftest' AND created_at >= ?"
        " ORDER BY seq",
        ((now - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ"),),
    )
    return [(r["created_at"], r["body"]) for r in rows]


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


async def _open(db: Database, state: Any, want: Want, before: str | None, at: datetime) -> str | None:  # fmt: skip
    """The card's id, or None when it could not be made (no such team): tried again at the next look. A failure half way (the
    card's message is posted before the card is filled in) is tried once a day only, never at every look."""
    from hub.teams import pipeline

    if not hasattr(state, "incident_failed"):
        state.incident_failed = {}
    failed: dict[str, datetime] = state.incident_failed
    if want.key in failed and at - failed[want.key] < timedelta(days=1):
        return None
    # only a lead that is an agent can hold a card (a team still being set up has none yet)
    lead = await db.fetchone(
        "SELECT a.id FROM teams t JOIN agents a ON a.id=t.lead_agent_id AND a.revoked_at IS NULL WHERE t.id=?",
        (TEAM,),
    )
    body = want.body + (f"\n\nThe card before this one: {before}" if before else "")
    try:
        made = await pipeline.add_task(db, state, HUB, TEAM, want.title, body, assignee=lead["id"] if lead else None)  # fmt: skip
    except HubError as e:
        log.warning("no card for what repeats: %s", str(e.detail)[:200])
        return None
    except Exception:
        log.exception("a card for what repeats could not be made")
        failed[want.key] = at
        return None
    return made["id"]


async def look(db: Database, state: Any, at: datetime | None = None) -> None:
    """One pass."""
    if await clockguard.holds():  # a clock that jumped makes every job look late
        return
    at = at or datetime.now(UTC)
    stamp = at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    on = state.settings.incident_cards == "on"
    worse_on = on and state.settings.worse_cards == "on"

    def live(key: str) -> bool:  # a card is made; else only "would open"
        if key.startswith("probe:"):  # the test message has its own word for a card
            return on and state.settings.message_probe == "cards"
        return worse_on if key.startswith("worse:") else on

    run = _data_dir(state.settings) / "run"
    lines, jobs = await asyncio.to_thread(lambda: (read_lines(run), read_jobs(run)))
    rows = await _rows(db)
    open_, after = set(), {}
    for key, row in rows.items():
        if row["closed_at"] is not None:
            if closed := _at(row["closed_at"]):
                after[key] = closed
        elif row["task_id"] is None:
            if not live(key):  # switched on, what it would have opened is opened
                open_.add(key)
        elif await _closed(db, row["task_id"]):
            await _close(db, key, stamp)
            after[key] = at
        else:
            open_.add(key)
    measures = await asyncio.to_thread(speed.read_rows, run.parent / "measures.jsonl")
    want = wanted(lines, jobs, after, at, await _posts(db, at), await parked(db, at), measures)
    # lesson cards (hub.machines.lessons) share the table: they are not this look's to take off, and count in their own week
    practice = {k for k, r in rows.items() if r["closed_at"] is None and r["task_id"] is None and not k.startswith("lesson:")}  # fmt: skip
    new = [w for w in want if w.key not in open_]
    # switched on, what only would open is written down beside the day's three: it takes no card's place and never makes the
    # card that lists what did not fit
    only_would = [w for w in new if on and not live(w.key)]
    new = [w for w in new if w not in only_would]
    # switched on, only real cards count against the day; in practice what it would have opened does, as it would then
    used = sum(
        1 for k, r in rows.items()
        if k != MANY and not k.startswith("lesson:") and (r["task_id"] or not on) and (got := _at(r["opened_at"])) and got.date() == at.date()
    )  # fmt: skip
    room = max(0, A_DAY - used)
    opened, rest = new[:room], new[room:]
    # a "would open" whose reason is gone is taken off the page, in practice and switched on alike
    gone = practice - {w.key for w in want} - {MANY}
    if MANY in practice and not rest:
        gone.add(MANY)
    for key in gone:
        await _close(db, key, stamp)
    if rest and MANY not in open_:
        listed = "\n".join(f"- {w.title}" for w in rest[:40])
        body = f"More came back today than get a card of their own:\n{listed}\n\n{WHERE}"
        opened = [*opened, Want(MANY, f"{PREFIX}more than a day's cards", body)]
    opened = [*opened, *only_would]
    for w in opened:
        before = rows[w.key]["task_id"] if w.key in rows else None
        if not live(w.key):
            await _keep(db, w, None, stamp)
            log.info("would open: %s", w.title)
        elif task_id := await _open(db, state, w, before, at):
            await _keep(db, w, task_id, stamp)


async def would_open(db: Database) -> list[str]:
    """For the System page, in practice: the titles."""
    rows = await db.fetchall(
        "SELECT title FROM incident_cards WHERE task_id IS NULL AND closed_at IS NULL ORDER BY opened_at, key"
    )
    return [r["title"] for r in rows]


async def loop(db: Database, state: Any, every_s: float = 300.0) -> None:
    from hub.machines import lessons

    while True:
        try:
            await look(db, state)
            await lessons.look(db, state)
            alive.beat()
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("the look at what repeats failed")
        await asyncio.sleep(every_s)
