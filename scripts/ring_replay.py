"""ROOM-RING-BUNDLE phase 1: replay the wakes of a window against two rules, from a READ-ONLY hub.db.

  uv run python scripts/ring_replay.py [--db PATH] [--since 2026-12-27] [--windows 120,300]

Method. An actual ring is a delivered `wake_log` row that is not a retry or a reminder. Its causes are the messages that were for
that agent (the hub's own SQL: DM, @mention, thread reply, or a room with notify=all) since its previous ring, at most 30 minutes
back. Then:
  tagged    a ring whose causes are all untagged room posts is gone;
  lead N    leading-edge bundling: the first ring caused by room messages goes as it did; later ones within N seconds of it are
            collected into ONE trailing ring at the end of the window, sent only if something of it was still unread then (read
            times from receipt_events), and that ring opens the next window. A DM, the owner or requires_ack rings at once and
            takes along what was collected.
Retries and reminders stay with the ring before them. A ring with no cause found is kept as it was. The `fyi` columns are
ESTIMATES (history has no cc): without the mentions that open like thanks or status (loose), and of those only the ones that ask
nothing, no "?" or "please" (strict). The seqs are listed so they can be checked.

Limits: today's memberships and notify values; reads happened after the actual rings, which were never later than the simulated."""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run as a file: find `hub`

from hub.delivery import addressed, notices  # noqa: E402

DEFAULT_DB = Path.home() / "Library/Application Support/agent-infra/hub/hub.db"
LOOKBACK = timedelta(minutes=30)
OWNER = "ayman"
# who a post is addressed to, before it says anything: "@name", "Lead.", "Duet, engineer 2:", "**Malachi:**"
_ADDRESS = re.compile(
    r"^([\s*_#>-]*(@[\w.-]+|lead( for \w+)?|duet|malachi|engineer \d)\s*[,.:]?[\s*]+)+",
    re.IGNORECASE,
)
_OPENS = re.compile(
    r"^(fyi|noted|ack\b|acknowledged|got it|received|taken\b|done\b|agreed|recorded|confirmed|status\b|update:|correction|"
    r"for the record|no action|you (are|were) right)",
    re.IGNORECASE,
)
_THANKS = re.compile(r"\b(thanks|thank you|thx)\b", re.IGNORECASE)


def reads_like_fyi(body: str) -> bool:
    text = _ADDRESS.sub("", body).lstrip(" *_#>-")
    return bool(_OPENS.match(text) or _THANKS.search(text[:80]))


@dataclass(frozen=True)
class Event:
    seq: int
    at: datetime
    dm: bool
    mentioned: bool
    threaded: bool
    owner: bool
    requires_ack: bool
    body: str
    read_at: datetime | None = None  # when the agent's read cursor first passed it

    @property
    def addressed(self) -> bool:
        return self.dm or self.mentioned or self.threaded

    @property
    def immediate(self) -> bool:
        return self.dm or self.owner or self.requires_ack

    @property
    def fyi_loose(self) -> bool:
        """Opens like thanks or status: a mention the sender could perhaps have sent as cc."""
        return self.mentioned and not self.immediate and reads_like_fyi(self.body)

    @property
    def fyi(self) -> bool:
        """The strict form: and asks nothing."""
        low = self.body.lower()
        return self.fyi_loose and "?" not in low and "please" not in low


@dataclass
class Ring:
    at: datetime
    events: list[Event] = field(default_factory=list)
    followups: int = 0  # retries and reminders of this ring


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def is_followup(reason: str) -> bool:
    return reason.startswith(("retry ", "hub: retry", "hub: reminder"))


def keep_addressed(e: Event) -> bool:
    return e.addressed


def keep_not_fyi(e: Event) -> bool:
    return e.addressed and not e.fyi


def keep_not_fyi_loose(e: Event) -> bool:
    return e.addressed and not e.fyi_loose


def simulate(rings: list[Ring], keep=None, window: float = 0) -> int:
    """Rings (with their follow-ups) left under a filter on causes and/or leading-edge bundling."""
    total = 0
    end: datetime | None = None  # the open window's end
    held: list[Event] = []  # collected for the trailing ring
    followups = 0
    span = timedelta(seconds=window)

    def close(now: datetime | None) -> None:
        nonlocal total, end, held, followups
        while end is not None and (now is None or now > end):
            unread = any(e.read_at is None or e.read_at > end for e in held)
            total += (1 + followups) if unread else 0
            end = end + span if unread else None  # the trailing ring opens the next window
            held, followups = [], 0

    for ring in rings:
        events = [e for e in ring.events if keep is None or keep(e)]
        if ring.events and not events:
            continue
        if not window or not events:
            total += 1 + ring.followups
            continue
        urgent = any(e.immediate for e in events)
        first = ring.at if urgent else min(e.at for e in events)
        close(first)
        if urgent:
            total += 1 + ring.followups
            held, followups = [], 0
        elif end is None:
            total += 1 + ring.followups
            end = ring.at + span
        else:
            held += events
            followups = max(followups, ring.followups)
    close(None)
    return total


def events_for(con: sqlite3.Connection, agent: str, since: str) -> list[Event]:
    sql = (
        "SELECT m.seq, m.created_at, m.sender_id, m.body, m.requires_ack, r.kind AS rkind,"
        f" {addressed.mention_sql(':me')} AS mentioned, {addressed.thread_sql(':me')} AS threaded,"
        " (SELECT MIN(e.at) FROM receipt_events e WHERE e.room_id=m.room_id AND e.agent_id=:me AND e.kind='read'"
        " AND e.seq >= m.seq) AS read_at"
        " FROM members mem JOIN rooms r ON r.id=mem.room_id JOIN messages m ON m.room_id=mem.room_id"
        " WHERE mem.agent_id=:me AND m.sender_id != :me AND mem.notify != 'none' AND m.created_at >= :since"
        f" AND (mem.notify='all' OR {addressed.addressed_sql(':me')}) AND {notices.rings_sql(':me')} ORDER BY m.seq"  # noqa: S608
    )
    if not any(c["name"] == "cc" for c in con.execute("PRAGMA table_info(messages)")):
        sql = sql.replace(
            addressed.cc_sql(":me"), "0"
        )  # a database from before `cc` (069): nobody was ever copied
    rows = con.execute(sql, {"me": agent, "since": since}).fetchall()
    return [
        Event(
            r["seq"],
            parse(r["created_at"]),
            r["rkind"] == "dm",
            bool(r["mentioned"]),
            bool(r["threaded"]),
            r["sender_id"] == OWNER,
            bool(r["requires_ack"]),
            r["body"],
            parse(r["read_at"]) if r["read_at"] else None,
        )
        for r in rows
    ]


def load(con: sqlite3.Connection, since: str) -> dict[str, tuple[str, list[Ring]]]:
    """agent -> (wake type, its rings in the window with their causes)."""
    early = (parse(since + "T00:00:00+00:00" if len(since) == 10 else since) - LOOKBACK).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    out: dict[str, tuple[str, list[Ring]]] = {}
    agents = con.execute(
        "SELECT id, json_extract(wake,'$.type') AS type FROM agents WHERE wake IS NOT NULL AND revoked_at IS NULL ORDER BY id"
    ).fetchall()
    for a in agents:
        log = con.execute(
            "SELECT at, reason FROM wake_log WHERE agent_id=? AND at >= ? AND ok=1 AND type != 'suppressed' ORDER BY at",
            (a["id"], since),
        ).fetchall()
        if not log:
            continue
        events = events_for(con, a["id"], early)
        rings: list[Ring] = []
        for row in log:
            at = parse(row["at"])
            if rings and is_followup(row["reason"] or ""):
                rings[-1].followups += 1
                continue
            start = max(rings[-1].at, at - LOOKBACK) if rings else at - LOOKBACK
            rings.append(Ring(at, [e for e in events if start < e.at <= at]))
        out[a["id"]] = (a["type"], rings)
    return out


def table(data: dict[str, tuple[str, list[Ring]]], windows: list[float]) -> str:
    cols: list[tuple[str, object, float]] = [("actual", None, 0), ("tagged", keep_addressed, 0)]
    cols += [(f"lead {w:g}", None, w) for w in windows]
    cols += [(f"tagged+{w:g}", keep_addressed, w) for w in windows]
    cols += [(f"+fyi {w:g}", keep_not_fyi, w) for w in windows]
    cols += [(f"+fyi loose {w:g}", keep_not_fyi_loose, w) for w in windows]
    head: tuple[str, ...] = ("agent", "wake", *(c[0] for c in cols))
    rows: list[tuple[str, ...]] = [head]
    totals = [0] * len(cols)
    for agent, (kind, rings) in sorted(
        data.items(), key=lambda kv: -sum(1 + r.followups for r in kv[1][1])
    ):
        n = [simulate(rings, keep, w) for _, keep, w in cols]  # type: ignore[arg-type]
        totals = [t + x for t, x in zip(totals, n, strict=True)]
        rows.append((agent, kind, *map(str, n)))
    rows.append(("TOTAL", "", *map(str, totals)))
    widths = [max(len(r[i]) for r in rows) for i in range(len(head))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)) for r in rows)


def notes(data: dict[str, tuple[str, list[Ring]]]) -> str:
    out = []
    unattributed = sum(1 for _, rings in data.values() for r in rings if not r.events)
    out.append(f"rings with no cause found (kept in every column): {unattributed}")
    out.append("fyi estimate, mention seqs counted as cc; * = strict too (spot-check these):")
    for agent, (_, rings) in data.items():
        seqs = {e.seq: "*" if e.fyi else "" for r in rings for e in r.events if e.fyi_loose}
        if seqs:
            out.append(f"  {agent}: {', '.join(f'{s}{seqs[s]}' for s in sorted(seqs))}")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="replay wakes under tagged-only and bundling (read-only)"
    )
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--since", default="2026-12-27", help="UTC date or ISO time")
    ap.add_argument("--windows", default="120,300", help="bundle windows, seconds")
    args = ap.parse_args()
    con = sqlite3.connect(
        f"file:{args.db.resolve().as_posix().replace(' ', '%20')}?mode=ro", uri=True
    )
    con.row_factory = sqlite3.Row
    try:
        data = load(con, args.since)
    finally:
        con.close()
    print(
        f"wakes since {args.since}\n{table(data, [float(w) for w in args.windows.split(',')])}\n{notes(data)}"
    )


if __name__ == "__main__":
    main()
