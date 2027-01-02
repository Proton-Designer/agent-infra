"""DB-GUARD, practice half: is hub.db whole, looked at before every start of the hub, and what would be done if it were not. It
reads only. A damaged file is said loudly (`run/say/database.txt`, which scripts/heartbeat.sh sends without the hub), with the copy
that would be used and how many messages would be missing; the start goes on as ever, and nothing is put in place.

"Cannot tell" (locked, no space, not enough time) is not "damaged": nothing is said, and the log has a line."""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ops import backup

OK, DAMAGED, CANNOT_TELL = "ok", "damaged", "cannot tell"
LIMIT_S = 20.0
# SQLite's own words for a file that is not whole; every other error says nothing about the file
_BROKEN = re.compile(r"malformed|not a database|disk image", re.I)


@dataclass
class Found:
    state: str
    copy: Path | None = None  # the newest backup that is whole
    made_at: datetime | None = None
    missing: int | None = None  # messages that are not in it; None: the damaged file does not say


def _open(path: Path, limit_s: float, copy: bool = False) -> sqlite3.Connection:
    """`copy`: a backup, which nobody writes: read as it lies there, or SQLite leaves its two side files next to it."""
    how = "mode=ro&immutable=1" if copy else "mode=ro"
    con = sqlite3.connect(f"{path.resolve().as_uri()}?{how}", uri=True, timeout=2)
    end = time.monotonic() + limit_s
    con.set_progress_handler(lambda: time.monotonic() > end, 20_000)  # true = interrupt
    return con


def state_of(path: Path, limit_s: float = LIMIT_S, copy: bool = False) -> str:
    try:
        with contextlib.closing(_open(path, limit_s, copy)) as con:
            # not quick_check: it never compares an index with its table, and older SQLite (3.40, on Linux) not even their counts
            got = con.execute("PRAGMA integrity_check(1)").fetchone()
    except sqlite3.DatabaseError as e:
        return DAMAGED if _BROKEN.search(str(e)) else CANNOT_TELL
    except OSError:
        return CANNOT_TELL
    return OK if got and got[0] == "ok" else DAMAGED


def _newest_message(path: Path) -> int | None:
    with (
        contextlib.suppress(sqlite3.Error, OSError, TypeError),
        contextlib.closing(_open(path, 5, copy=True)) as con,
    ):
        return int(con.execute("SELECT MAX(seq) FROM messages").fetchone()[0])
    return None


def _since(copy: Path, damaged: Path) -> int | None:
    """How many messages the damaged file has beyond the copy, as far as it can still be read."""
    last = _newest_message(copy)
    if last is None:
        return None
    with (
        contextlib.suppress(sqlite3.Error, OSError, TypeError),
        contextlib.closing(_open(damaged, 5)) as con,
    ):
        return int(
            con.execute("SELECT COUNT(*) FROM messages WHERE seq > ?", (last,)).fetchone()[0]
        )
    return None


def look(db: Path, backups: Path, limit_s: float = LIMIT_S) -> Found:
    if not db.is_file():  # a first start makes one
        return Found(CANNOT_TELL)
    copies = backup.all_of(backups) if backups.is_dir() else []
    state = state_of(db, limit_s)
    if (
        state == OK and copies and db.stat().st_size == 0
    ):  # empty is whole to SQLite; only a first start may find it so
        state = DAMAGED
    if state != DAMAGED:
        return Found(state)
    for copy in reversed(copies):
        if state_of(copy, copy=True) == OK:
            return Found(DAMAGED, copy, backup.made_at(copy), _since(copy, db))
    return Found(DAMAGED)


def sentence(found: Found) -> str:
    """For a person's phone: no path, no content, nothing of the file."""
    if found.copy is None or found.made_at is None:
        return "The hub's database is damaged, and no backup of it is whole. Nothing was changed."
    at = found.made_at.astimezone()
    when = (
        f"{at:%b} {at.day}, {at.hour % 12 or 12}:{at.minute:02d} {'AM' if at.hour < 12 else 'PM'}"
    )
    lost = "how many messages are newer cannot be read" if found.missing is None else f"{found.missing} newer messages would be missing"  # fmt: skip
    return (
        f"The hub's database is damaged. The backup of {when} is whole; {lost}. Nothing was changed: "
        "putting it back is yours to decide."
    )


def say(run_dir: Path, name: str, text: str) -> None:
    """Leave a sentence for scripts/heartbeat.sh, which sends each new one once; "" takes it back."""
    path = run_dir / "say" / f"{name}.txt"
    if not text:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{name}.{os.getpid()}")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text + "\n")
    os.replace(tmp, path)


def before_start(db: Path, backups: Path, run_dir: Path) -> str:
    """Called by `ops run hub`. Returns the line for the log, "" when all is well. Never raises and never holds a start up."""
    try:
        found = look(db, backups)
        if found.state != CANNOT_TELL:  # a look that says nothing takes nothing back
            say(run_dir, "database", sentence(found) if found.state == DAMAGED else "")
        if found.state == DAMAGED:
            return f"DB-GUARD (practice): {sentence(found)} It would use {found.copy.name if found.copy else 'no copy'}."
        return "" if found.state == OK or not db.exists() else "DB-GUARD: the database could not be checked before this start"  # fmt: skip
    except Exception as e:  # noqa: BLE001  the hub starts whatever this finds
        return f"DB-GUARD: the check itself failed ({type(e).__name__})"
