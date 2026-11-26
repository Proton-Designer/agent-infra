"""What the Brain costs the agents that use it (TASK-216): one token estimate, and an optional local usage log.

The log (BRAIN_USAGE_LOG=1; its own SQLite file, never hub.db, mode 0600, 90 days) holds tool names, agent ids, drive ids, token
counts and the search query text. NEVER note text, titles or summaries. A search that returned a note from a restricted domain keeps
only the query's hash; a note found to be private is forgotten at once."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from brain.mcp.access import RESTRICTED

KEEP_S = 90 * 86400
FOLLOW_CALLS = (
    3  # a read within this many of the same agent's later calls counts as following the search
)
QUERY_MAX = 200
SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (ts REAL NOT NULL, agent TEXT NOT NULL, tool TEXT NOT NULL, tokens INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS searches (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, agent TEXT NOT NULL, query_hash TEXT NOT NULL, query TEXT NOT NULL,
  ids TEXT NOT NULL, read TEXT NOT NULL DEFAULT '[]', later INTEGER NOT NULL DEFAULT 0, tokens INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS reads (ts REAL NOT NULL, agent TEXT NOT NULL, tool TEXT NOT NULL, drive_id TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS searches_agent ON searches(agent, id);
CREATE TABLE IF NOT EXISTS refusals (ts REAL NOT NULL, tool TEXT NOT NULL, reason TEXT NOT NULL);
"""
READ_TOOLS = frozenset({"read_note", "neighbors", "get_note"})


def estimate_tokens(value: Any) -> int:
    """~4 characters a token, the one place this is decided."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return math.ceil(len(text) / 4)


# set by search_notes when ANY row it found is restricted, including rows on pages the caller has not been shown
log = logging.getLogger("brain.usage")
restricted_found: ContextVar[bool] = ContextVar("brain_restricted_found", default=False)


def restricted(domain: str | None) -> bool:
    d = (domain or "").casefold()
    return any(d == r or d.startswith(r + "/") for r in RESTRICTED)


def _forget(db: sqlite3.Connection, drive_id: str) -> None:
    db.execute("DELETE FROM reads WHERE drive_id=?", (drive_id,))
    for sid, ids, read in db.execute("SELECT id, ids, read FROM searches").fetchall():
        had = json.loads(ids)
        if drive_id in had:
            db.execute(
                "UPDATE searches SET ids=?, read=?, query='' WHERE id=?",
                (
                    json.dumps([i for i in had if i != drive_id]),
                    json.dumps([i for i in json.loads(read) if i != drive_id]),
                    sid,
                ),
            )


def forget_in(path: str, drive_id: str) -> None:
    """For the indexer, which does not keep the log open. Never creates the file; a log it cannot change is only warned about."""
    p = Path(path).expanduser()
    if not p.is_file():
        return
    try:
        db = sqlite3.connect(f"file:{p}?mode=rw", uri=True, timeout=2, isolation_level=None)
        try:
            _forget(db, drive_id)
        finally:
            db.close()
    except sqlite3.Error as e:
        log.warning("usage rows not forgotten: %s", type(e).__name__)


def record_refusal(tool: str, reason: str) -> None:
    """TASK-245: one write refused by the guards, for `brain doctor`. Tool name and a fixed reason word only. The writers are
    host processes, so they read the same settings as doctor; a log that cannot be written never changes the refusal."""
    try:
        from brain.mcp.config import BrainMcpSettings

        s = BrainMcpSettings()
        if not s.usage_log:
            return
        book = UsageLog(s.usage_db)
        try:
            book.db.execute("INSERT INTO refusals VALUES (?,?,?)", (book.clock(), tool, reason))
        finally:
            book.close()
    except Exception as e:  # noqa: BLE001
        log.warning("refusal not counted: %s", type(e).__name__)


class UsageLog:
    def __init__(self, path: str, clock=time.time) -> None:
        self.path, self.clock = Path(path).expanduser(), clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))
        self.db = sqlite3.connect(
            self.path, timeout=2, isolation_level=None, check_same_thread=False
        )
        self.db.executescript(SCHEMA)
        self._pruned = 0.0
        self.prune()

    def prune(self) -> None:
        now = self.clock()
        if now - self._pruned < 3600:
            return
        self._pruned = now
        for table in ("calls", "searches", "reads", "refusals"):
            self.db.execute(f"DELETE FROM {table} WHERE ts < ?", (now - KEEP_S,))  # noqa: S608 - fixed names

    def record(self, agent: str, tool: str, args: dict[str, Any], result: Any) -> None:
        self.prune()
        tokens, now = estimate_tokens(result), self.clock()
        self.db.execute("INSERT INTO calls VALUES (?,?,?,?)", (now, agent, tool, tokens))
        if tool in READ_TOOLS:
            drive_id = args.get("drive_id") or ((result or {}).get("note") or {}).get("drive_id")
            if drive_id:
                self.db.execute(
                    "INSERT INTO reads VALUES (?,?,?,?)", (now, agent, tool, str(drive_id))
                )
                self._follow(agent, str(drive_id))
        self.db.execute(
            "UPDATE searches SET later = later + 1 WHERE agent=? AND later < ?",
            (agent, FOLLOW_CALLS),
        )
        if tool == "search_notes":
            hits = (result or {}).get("results") or []
            query = str(args.get("query") or "")
            hidden = restricted_found.get() or any(restricted(h.get("domain")) for h in hits)
            keep = "" if hidden else query[:QUERY_MAX]
            self.db.execute(
                "INSERT INTO searches(ts, agent, query_hash, query, ids, tokens) VALUES (?,?,?,?,?,?)",
                (now, agent, hashlib.sha256(query.encode()).hexdigest(), keep,
                 json.dumps([h.get("drive_id") for h in hits]), tokens),
            )  # fmt: skip

    def _follow(self, agent: str, drive_id: str) -> None:
        for sid, ids, read in self.db.execute(
            "SELECT id, ids, read FROM searches WHERE agent=? AND later < ?", (agent, FOLLOW_CALLS)
        ).fetchall():
            got = json.loads(read)
            if drive_id in json.loads(ids) and drive_id not in got:
                self.db.execute(
                    "UPDATE searches SET read=? WHERE id=?", (json.dumps([*got, drive_id]), sid)
                )

    def forget(self, drive_id: str) -> None:
        """The note is gone or private: no row keeps pointing at it, and searches that returned it lose their query text."""
        _forget(self.db, drive_id)

    def used_ids(self, window_s: float = 60 * 86400) -> set[str] | None:
        """Notes read within the window, or None while the log itself is younger than the window (nothing is "unused" yet)."""
        since = self.clock() - window_s
        try:
            (oldest,) = self.db.execute("SELECT MIN(ts) FROM calls").fetchone()
            if oldest is None or oldest > since:
                return None
            return {
                r[0] for r in self.db.execute("SELECT drive_id FROM reads WHERE ts >= ?", (since,))
            }
        except (
            sqlite3.Error
        ) as e:  # a locked or damaged log only loses the "unused" prior, never the search
            log.warning("usage log unreadable: %s", type(e).__name__)
            return None

    def close(self) -> None:
        self.db.close()
