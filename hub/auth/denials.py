"""Refusals in the audit log, without one caller filling it.

A session whose token had ended asked every 30 s for weeks: half of all audit rows were that one line. So of the same refusal
(agent, address, path, reason) the first ROWS in an hour are rows of their own; the rest are counted, and the count becomes one row
when the hour is over: `more` = how many, `since` = when the counting began. Nothing is dropped: rows + `more` is the whole number
(ops/measure.py adds them up). hub/db/upkeep.py writes the counts: it
looks once a minute, and when the hub stops. A hub that is
killed loses the counts of the running hour, never the rows."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

import aiosqlite

from hub.auth.audit import audit
from hub.db.util import now

ROWS = 20
WINDOW_S = 3600.0
MAX_KEYS = 2000  # different refusals watched at once; over that the path is left out, so made-up paths cannot fill the memory

Key = tuple[str | None, str, str, str]  # agent, client address, path, reason


@dataclass
class Seen:
    began: float
    rows: int = 0
    more: int = 0
    since: str = ""


class Denials:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._seen: dict[Key, Seen] = {}

    def own_row(self, agent_id: str | None, ip: str, path: str, reason: str) -> bool:
        """Is this refusal a row of its own? If not, it is counted here."""
        key = (agent_id, ip, path, reason)
        if key not in self._seen and len(self._seen) >= MAX_KEYS:
            key = (None, "", "(many paths)", reason)
        seen = self._seen.setdefault(key, Seen(self._clock()))
        if seen.rows < ROWS:
            seen.rows += 1
            return True
        seen.since = seen.since or now()
        seen.more += 1
        return False

    def take(self, every: bool = False) -> dict[Key, Seen]:
        """The counts whose hour is over (`every`: all of them, the hub stops). Those hours begin anew."""
        t = self._clock()
        over = [k for k, s in self._seen.items() if every or t - s.began >= WINDOW_S]
        return {k: s for k in over if (s := self._seen.pop(k)).more}

    def give_back(self, taken: dict[Key, Seen]) -> None:
        """They could not be written: counted on, and due again at once."""
        for key, old in taken.items():
            new = self._seen.get(key)
            if new is not None:
                old.rows, old.more = max(old.rows, new.rows), old.more + new.more
            self._seen[key] = old

    async def write(self, conn: aiosqlite.Connection, taken: dict[Key, Seen]) -> None:
        for (agent_id, ip, path, reason), seen in taken.items():
            detail = {"reason": reason, "ip": ip, "more": seen.more, "since": seen.since}
            await audit(conn, agent_id, "auth.deny", path, detail)
