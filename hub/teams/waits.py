"""Why an open card may rightly be quiet: what its holder waits for, read from the record that already says so. Nothing here is stored:
a copy would drift, and a wait ends the moment its own record ends.

Read here: a question to Ayman that is still open, a usage limit, a child card being worked on, a test, build or deploy that agent-job
has queued or running on the hub's own machine. A paused team or hub is not asked about at all (hub.teams.forgotten). A wait stored on
the card itself (task_blockers) is not here: such a card is blocked, not quiet.

Each wait has a time by which it should have ended. Until then nobody is told of the card; after it the card is told of, naming the wait.
A queue on another machine is not visible here: a card whose holder waits in one is told of as before."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hub.db.conn import Database
from hub.delivery import quota

GRACE_S = 3600  # a question or a limit is overdue this long after the time it names
JOB_S = 12 * 3600  # a job queued or running for longer than this is overdue
RESUME_S = 3 * 3600  # after a wait has ended its holder gets this long before silence counts again
HISTORY_BYTES = 2_000_000  # of agent-job's history: more than a day of jobs, and a line a minute of each that waited


@dataclass(frozen=True)
class Wait:
    what: str  # the hub's own words
    due: str  # "" = as long as it takes: something else watches it


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _later(stamp: str, seconds: float) -> str:
    return _iso(datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(seconds=seconds))


def _epoch(value: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(str(value)), UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _alive(pid: object) -> bool:
    try:
        os.kill(int(str(pid)), 0)
    except (ValueError, ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


def _jobs_dir() -> Path:
    return Path(os.environ.get("AGENT_JOBS_DIR") or "~/.local/state/agent-jobs").expanduser()


def _notes(paths: Iterable[Path]) -> list[dict]:
    out = []
    for p in paths:
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue  # gone since it was listed, or half written
        if isinstance(d, dict) and _alive(d.get("pid")):
            out.append(d)
    return out


def jobs() -> dict[str, Wait]:
    """Per agent, its newest job in agent-job's own notes. Read only: the queue's locks and tickets are never touched."""
    found: dict[str, tuple[datetime, Wait]] = {}
    try:
        queued = _notes(_jobs_dir().glob("*.queue/*"))
        running = _notes(_jobs_dir().glob("*.holder"))
    except OSError:
        return {}
    for how, notes in (("queued", queued), ("running", running)):
        for d in notes:
            since, who = _epoch(d.get("since")), str(d.get("who") or "")
            lane = (
                d.get("lane") if d.get("lane") in ("test", "build", "drill", "deploy") else "test"
            )
            if since is None or not who or (who in found and found[who][0] >= since):
                continue
            text = f"a {lane} job, {how} since {since.strftime('%d %b %H:%M')} UTC"
            found[who] = (since, Wait(text, _iso(since + timedelta(seconds=JOB_S))))
    return {who: wait for who, (_, wait) in found.items()}


def _job_ended(who: str) -> str:
    try:
        with (_jobs_dir() / "waits.jsonl").open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - HISTORY_BYTES))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("who") == who and (ended := _epoch(d.get("ended"))):
            return _iso(ended)
    return ""


async def of(
    db: Database, who: str, at: datetime, queue: dict[str, Wait], card: str = ""
) -> list[Wait]:
    """What `who` waits for at `at` (`card`: and what that card itself waits for)."""
    out = [queue[who]] if who in queue else []
    for r in await db.fetchall(
        "SELECT deadline FROM owner_asks o WHERE asker_id=? AND answered_at IS NULL AND NOT EXISTS (SELECT 1 FROM task_blockers b"
        " WHERE b.until_kind='ask' AND b.until_id=o.id AND b.task_id != ?)",  # a question asked about another card holds that one
        (who, card),
    ):
        out.append(Wait("an answer from Ayman (ask_owner)", _later(r["deadline"], GRACE_S)))
    limits = await db.fetchall(
        "SELECT release_at AS until FROM quota_holds WHERE agent_id=? AND released_at IS NULL"
        " UNION SELECT five_hour_resets_at FROM agent_usage WHERE agent_id=? AND five_hour_pct>=? AND five_hour_resets_at>?",
        (who, who, quota.HOLD_PCT, _iso(at)),
    )
    if limits:
        out.append(
            Wait("its usage limit to reset", _later(max(r["until"] for r in limits), GRACE_S))
        )
    if card and await db.fetchone(
        "SELECT 1 FROM tasks WHERE parent_id=? AND state IN ('working','input_required','review')",
        (card,),
    ):
        out.append(Wait("a child card", ""))  # that card is watched itself
    return out


async def _ended_at(db: Database, who: str, card: str, jobs_too: bool) -> str:
    """When the newest such wait ended ("" = none on record)."""
    r = await db.fetchone(
        "SELECT MAX(at) AS at FROM (SELECT MAX(answered_at) AS at FROM owner_asks WHERE asker_id=:who"
        " UNION ALL SELECT MAX(released_at) FROM quota_holds WHERE agent_id=:who"
        " UNION ALL SELECT MAX(updated_at) FROM tasks WHERE parent_id=:card"
        " UNION ALL SELECT updated_at FROM hub_state WHERE key='paused' AND updated_by IS NOT NULL)",
        {"who": who, "card": card},
    )
    return max((r["at"] if r else None) or "", _job_ended(who) if jobs_too else "")


async def judge(
    db: Database,
    who: str,
    at: datetime,
    queue: dict[str, Wait],
    card: str = "",
    after_job: bool = True,
) -> str | None:
    """A card is quiet and it is the turn of `who`. None = rightly so: it waits, or a wait ended less than RESUME_S ago. Else somebody
    is told, and this is which wait is overdue ("" = the hub knows of none). `after_job` False: a job that has ended gives no time
    of its own (one queued or running still counts)."""
    held = await of(db, who, at, queue, card)
    if any(not w.due or w.due > _iso(at) for w in held):
        return None
    if await _ended_at(db, who, card, after_job) >= _iso(at - timedelta(seconds=RESUME_S)):
        return None
    return " and ".join(sorted({w.what for w in held}))
