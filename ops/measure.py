"""One line of numbers a day, kept 90 days: does the hub get slower or bigger? `python -m ops measure` (the nightly self-test runs
it) writes `<data>/measures.jsonl`; `--show` prints the last lines. It reads the database read-only and asks a few questions of the
hub over loopback; it changes nothing but its own file. A number that could not be taken is None ("not known"), never 0.

The line is about the last whole local day (`day`); sizes, memory and answer times are those of the moment (`at`)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import statistics
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ops import health
from ops.paths import Layout

KEEP_DAYS = 90
LIVE_S = (
    600  # a recipient that read, wrote or called a tool in the ten minutes before was there to read
)
ASKED = 10  # times each question is put; the middle answer counts
HUB = "http://127.0.0.1:8700"
# what an agent asks all day; all five only read, and the self-test's own identity may ask them
QUESTIONS = {
    "ready": "/readyz",
    "unread": "/v1/inbox/peek",
    "agents": "/v1/agents",
    "rooms": "/v1/rooms",
    "tasks": "/v1/tasks?claimed_by=me",
}

Numbers = dict[str, Any]


def path(lay: Layout) -> Path:
    return lay.data / "measures.jsonl"


def day_bounds(now: datetime) -> tuple[str, datetime, datetime]:
    """(name, start, end) of the last whole local day, as UTC times. Built from dates, so a day of 23 or 25 hours is one too."""
    today = now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    start, end = ((d.astimezone().astimezone(UTC)) for d in (today - timedelta(days=1), today))
    return f"{today - timedelta(days=1):%Y-%m-%d}", start, end


def _text(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _seconds(at: str) -> float:
    return datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()


def spread(values: Iterable[float]) -> Numbers:
    """How many, the middle one, and the one that 9 of 10 stay under."""
    got = sorted(values)
    if not got:
        return {"n": 0, "half": None, "nine_of_ten": None}
    return {
        "n": len(got),
        "half": round(statistics.median(got), 1),
        "nine_of_ten": round(got[max(0, -(-9 * len(got) // 10) - 1)], 1),
    }


# ---------------------------------------------------------------------------------------------------------- the database


def delivery(c: sqlite3.Connection, start: datetime, end: datetime) -> Numbers:
    """Seconds from a message to the moment its recipient read it, or had it shown in its window: direct messages and mentions, between agents that were there
    when it was sent, without the card changes nobody is rung for. Else the number mostly shows who was switched off. `unread` = such a message not read by now."""
    people = {r[0] for r in c.execute("SELECT id FROM agents WHERE kind IN ('human','system')")}
    others: dict[str, set[str]] = defaultdict(set)
    for room, agent in c.execute(
        "SELECT m.room_id, m.agent_id FROM members m JOIN rooms r ON r.id=m.room_id WHERE r.kind='dm'"
    ):
        others[room].add(agent)
    lo, hi = _text(start), _text(end)
    early = _text(start - timedelta(seconds=LIVE_S))
    seen: dict[str, list[float]] = defaultdict(list)  # agent -> when it did something
    reads: dict[tuple[str, str], list[tuple[int, float]]] = defaultdict(list)
    for room, agent, kind, seq, at in c.execute(
        "SELECT room_id, agent_id, kind, seq, at FROM receipt_events WHERE at>=? ORDER BY id",
        (early,),
    ):
        when = _seconds(at)
        if kind == "read":
            reads[room, agent].append((seq, when))
            seen[agent].append(when)
    # A session with a channel has a message in its window long before it calls read_inbox, which may be half an hour later. When
    # it reports what it showed, the hub ends that message's wake timer and stamps rung 1 then (hub/delivery/channel_state.py): that
    # moment counts as read. Only for an agent whose sessions do report; a push that did not arrive is never stamped.
    shown = {
        (agent, seq): _seconds(at)
        for agent, seq, at in c.execute(
            "SELECT agent_id, seq, done_at FROM ladder_items WHERE done_at IS NOT NULL AND created_at>=?"
            " AND (fired='1' OR fired LIKE '%,1') AND 'displayed:' || agent_id IN (SELECT key FROM hub_state)",
            (early,),
        )
    }
    messages = c.execute(
        "SELECT seq, room_id, sender_id, mentions, created_at, kind FROM messages WHERE created_at>=? AND created_at<?"
        " ORDER BY seq",
        (early, hi),
    ).fetchall()
    for _seq, _room, sender, _m, at, _k in messages:
        seen[sender].append(_seconds(at))
    # an agent in a long turn neither reads nor writes, and its messages wait the longest: its tool calls count too
    for agent, at in c.execute(
        "SELECT agent_id, at FROM audit_log WHERE at>=? AND at<? AND action LIKE 'mcp.%' AND agent_id IS NOT NULL",
        (early, hi),
    ):
        seen[agent].append(_seconds(at))
    waits, unread = [], 0
    for seq, room, sender, mentions, at, kind in messages:
        if at < lo or kind in ("system", "status", "task_update"):
            continue
        if sender == "selftest-echo":  # the message probe answers itself at once: no agent waited
            continue
        named = set(json.loads(mentions)) if mentions else set()
        sent = _seconds(at)
        for agent in (others.get(room, set()) | named) - people - {sender, "everyone"}:
            if not any(sent - LIVE_S <= t < sent for t in seen.get(agent, ())):
                continue
            read = next(
                (t for s, t in reads.get((room, agent), ()) if s >= seq and t >= sent), None
            )
            if (at_window := shown.get((agent, seq))) is not None:
                read = at_window if read is None else min(read, at_window)
            if read is None:
                unread += 1
            else:
                waits.append(read - sent)
    return {**spread(waits), "unread": unread}


def rings(c: sqlite3.Connection, start: datetime, end: datetime) -> Numbers:
    """Rings tried, those that got through, and the reasons of the others. One held back because the agent is busy or was just
    seen is not a failure: it comes again or is not needed."""
    got = c.execute(
        "SELECT ok, error, COUNT(*) FROM wake_log WHERE type<>'suppressed' AND at>=? AND at<? GROUP BY ok, error",
        (_text(start), _text(end)),
    ).fetchall()
    return {
        "tried": sum(n for _, _, n in got),
        "ok": sum(n for ok, _, n in got if ok),
        "not": {str(error): n for ok, error, n in got if not ok},
    }


def refusals(c: sqlite3.Connection, start: datetime, end: datetime) -> Numbers:
    rows = c.execute(
        "SELECT detail FROM audit_log WHERE action='auth.deny' AND at>=? AND at<?",
        (_text(start), _text(end)),
    )
    why: Counter[str] = Counter()
    for (detail,) in rows:
        reason, n = None, 1
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            got = json.loads(detail)
            reason = got.get("reason")
            n = int(got.get("more") or 1)  # a counted row (hub/auth/denials.py)
        why[str(reason or "?")] += n
    return {"n": sum(why.values()), "why": dict(why.most_common(5))}


def _noted(c: sqlite3.Connection, key: str, day: str) -> Numbers | None:
    row = c.execute("SELECT value FROM hub_state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]).get(day) if row else None


def slow_database(c: sqlite3.Connection, day: str) -> Numbers | None:
    """Waits and held writes over a second that day, and the places in the code (hub/db/conn.py). None: the hub notes none."""
    return _noted(c, "slow_db", day)


def hub_start(c: sqlite3.Connection, day: str) -> Numbers | None:
    """The slowest start of the hub that day, in seconds (hub/alive.py). None: it did not start that day."""
    return _noted(c, "hub_start", day)


def stood_still(c: sqlite3.Connection, day: str) -> Numbers | None:
    """The longest moment of that day in which nothing in the hub could run, and how many were over a second (hub/alive.py)."""
    row = c.execute("SELECT value FROM hub_state WHERE key='loop_lag'").fetchone()
    return json.loads(row[0]).get(day) if row else None


def tables(c: sqlite3.Connection) -> Numbers:
    """MB of the ten biggest tables, each with its indexes."""
    owner = dict(c.execute("SELECT name, tbl_name FROM sqlite_master"))
    size: Counter[str] = Counter()
    for name, n in c.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"):
        size[owner.get(name, name)] += n
    return {name: round(n / 2**20, 1) for name, n in size.most_common(10)}


# --------------------------------------------------------------------------------------------------------- files, memory


def _mb(p: Path) -> float | None:
    try:
        return round(p.stat().st_size / 2**20, 1)
    except OSError:
        return None


def sizes(lay: Layout) -> Numbers:
    logs = {p.name: _mb(p) for p in lay.logs.glob("*.log")} if lay.logs.is_dir() else {}
    copies = list(lay.backups.glob("*.db")) if lay.backups.is_dir() else []
    big = sorted(logs.items(), key=lambda kv: -(kv[1] or 0))[:5]
    return {
        "database": _mb(lay.hub_db),
        "logs": round(sum(v or 0 for v in logs.values()), 1),
        "biggest_logs": dict(big),
        "backups": round(sum(_mb(p) or 0 for p in copies), 1),
        "backup_copies": len(copies),
    }


# which process is which service: a part of its command. The `uv` shells and ops/supervise.py above one carry the same words
# and are not it; the ports keep a drill's copy, which runs the same modules, out.
SERVICES = (
    ("hub", ("-m hub.serve", "--port 8700")),
    ("brain-mcp", ("brain.mcp.__main__:build", "--port 8710")),
    ("brain-indexer", ("-m brain run",)),
    ("team-supervisor", ("-m hub_teams supervise",)),
    ("hub-node", ("-m hub_node",)),
    ("neo4j", ("java", "neo4j")),
)


def memory_each(procs: list[health.Proc]) -> Numbers | None:
    """MB of each service by itself: one figure for all of them hides which one grows. A service not seen has no entry."""
    got: defaultdict[str, float] = defaultdict(float)
    for p in procs:
        if p.wrapper or "supervise.py" in p.cmd:
            continue
        for name, marks in SERVICES:
            if all(m in p.cmd for m in marks):
                got[name] += p.mb
                break
    return {k: round(v) for k, v in got.items()} or None


def supervisor_turns(state: Path, day: str) -> Numbers | None:
    """How long the team supervisor's turns took that day, in ms, from its own log (`pass` lines: one a minute, and every slow
    one, so `n` is not the number of turns). The log's times are local, as `day` is. None: no line of that day is left."""
    got: list[float] = []
    for name in ("supervisor.log.1", "supervisor.log"):
        with contextlib.suppress(OSError), (state / name).open(errors="replace") as f:
            for line in f:
                if day not in line or '"pass"' not in line:
                    continue
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    row = json.loads(line)
                    if row["event"] == "pass" and row["ts"].startswith(day):
                        got.append(float(row["ms"]))
    if not got:
        return None
    return {**spread(got), "longest": max(got), "over_2s": sum(ms >= 2000 for ms in got)}


# ------------------------------------------------------------------------------------------------------- answers, in ms


def ask(url: str, token: str = "") -> tuple[int, float]:
    """(status, milliseconds); status 0 = no answer."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})  # noqa: S310
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=10) as got:  # noqa: S310 (loopback, or the hub's own public name)
            got.read()
            status = got.status
    except urllib.error.HTTPError as e:
        status = e.code
    except (OSError, ValueError):
        status = 0
    return status, (time.perf_counter() - t0) * 1000


def answers(
    token: str, asker: Callable[[str, str], tuple[int, float]] = ask, hub: str = HUB
) -> Numbers:
    out: Numbers = {}
    for name, where in QUESTIONS.items():
        got = [asker(hub + where, "" if name == "ready" else token) for _ in range(ASKED)]
        good = [ms for status, ms in got if status == 200]
        # fewer good answers than half: the middle of the rest would say nothing
        out[name] = round(statistics.median(good), 1) if len(good) > ASKED / 2 else None
    return out


def public_door(base: str, asker: Callable[[str, str], tuple[int, float]] = ask) -> float | None:
    """Milliseconds until the public address refuses a caller without a token (401 is its right answer)."""
    if not base.startswith("https://"):
        return None
    status, ms = asker(base.rstrip("/") + "/mcp", "")
    return round(ms, 1) if status == 401 else None


# ------------------------------------------------------------------------------------------------------------- the line


def take(
    lay: Layout, now: datetime, token: str = "", public: str = "", asker=ask, hub: str = HUB
) -> Numbers:
    day, start, end = day_bounds(now)
    line: Numbers = {"day": day, "at": _text(now) + "Z"}
    failed = []

    def add(name: str, get: Callable[[], Any]) -> None:
        try:
            line[name] = get()
        except Exception as e:  # noqa: BLE001  one number that cannot be taken must not cost the others
            line[name] = None
            failed.append(f"{name}: {type(e).__name__}")

    try:
        c = sqlite3.connect(f"{lay.hub_db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        c = None
    try:
        for name, of in (("delivery_s", delivery), ("rings", rings), ("refusals", refusals)):
            add(name, lambda of=of: of(c, start, end))  # type: ignore[arg-type]
        add("stood_still", lambda: stood_still(c, day))  # type: ignore[arg-type]
        add("slow_database", lambda: slow_database(c, day))  # type: ignore[arg-type]
        add("hub_start_s", lambda: hub_start(c, day))  # type: ignore[arg-type]
        add("tables_mb", lambda: tables(c))  # type: ignore[arg-type]
    finally:
        if c is not None:
            c.close()
    add("sizes_mb", lambda: sizes(lay))
    add("memory_mb", lambda: {k: round(v) for k, v in health.rss_mb().items()} or None)
    add("memory_each_mb", lambda: memory_each(health.processes()))
    state = Path(os.environ.get("TEAMS_STATE_DIR") or lay.home / ".local" / "state" / "agent-teams")
    add("supervisor_ms", lambda: supervisor_turns(state, day))
    add("answers_ms", lambda: answers(token, asker, hub))
    add("public_door_ms", lambda: public_door(public, asker))
    if failed:
        line["failed"] = failed
    return line


def read(file: Path) -> list[Numbers]:
    out = []
    with contextlib.suppress(OSError):
        for raw in file.read_text().splitlines():
            with contextlib.suppress(ValueError):
                row = json.loads(raw)
                if isinstance(row, dict) and isinstance(row.get("day"), str):
                    out.append(row)
    return out


def keep(file: Path, line: Numbers) -> None:
    """Put the line in: one a day (the later one counts), the newest KEEP_DAYS. Written whole and swapped in."""
    days = {row["day"]: row for row in read(file)}
    days[line["day"]] = line
    tmp = file.with_name(f".{file.name}.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        for day in sorted(days)[-KEEP_DAYS:]:
            f.write(json.dumps(days[day], separators=(",", ":")) + "\n")
    os.replace(tmp, file)


def say(row: Numbers) -> str:
    """One day in one line, for a person."""

    def of(part: str, key: str) -> Any:
        v = (row.get(part) or {}).get(key)
        return "not known" if v is None else v

    slow = {k: v for k, v in (row.get("answers_ms") or {}).items() if v is not None}
    worst = max(slow, key=lambda k: slow[k]) if slow else None
    return (
        f"{row['day']}  read after {of('delivery_s', 'half')} s (9 of 10 under {of('delivery_s', 'nine_of_ten')} s, "
        f"{of('delivery_s', 'n')} messages)  slowest answer {f'{worst} {slow[worst]} ms' if worst else 'not known'}  "
        f"longest standstill {of('stood_still', 'longest_ms')} ms  "
        f"database {of('sizes_mb', 'database')} MB  refused {of('refusals', 'n')}  hub and Brain {of('memory_mb', 'hub+brain')} MB"
    )
