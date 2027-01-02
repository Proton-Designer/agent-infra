"""THE LIST OF WHAT WENT WRONG (phase 7): `<data>/run/incidents.jsonl`, one line each, and this is the only thing that writes it.
A line: {id, at, key, what, did, held: true|false|null, by}, and `changed` when a version changed in the day before (ops/
versions.py). `key` names the service or job and the fault ("hub:keeper",
"job:backup"); `what` and `did` are fixed sentences, never the output of a program. The hub reads it and opens a card for what
comes back (hub/machines/incidents.py).

Nobody waits for a note: the hub's start, the keeper and the nightly backup write them. A lock that is not free within 2 s (a
writer frozen with it in hand) is done without: one short appended line is whole by itself, and nothing is trimmed then.

Kept 90 days, and never over 5 MB. The last KEEP_LAST lines stay whatever their age: a clock that jumps ahead must not empty the
list. Standard library only, and the Python of Apple's tools (3.9) reads it: ops/supervise.py and the keeper run without ours."""

from __future__ import annotations

import fcntl
import json
import os
import time
import uuid

FILE = "incidents.jsonl"
VERSIONS = "versions.json"  # written by ops/versions.py; read here, so that this file still needs nothing beside it
DAY_S = 86400
MAX_BYTES, TRIM_TO = 5_000_000, 4_000_000
KEEP_S = 90 * 86400
KEEP_LAST = 500
LOCK_WAIT_S, LOCK_STEP_S = 2.0, 0.05
_AT = "%Y-%m-%dT%H:%M:%SZ"


def stamp(now: float) -> str:
    return time.strftime(_AT, time.gmtime(now))


def changed(run_dir: str, within_s: float = DAY_S, now: float | None = None) -> list[dict]:
    """The version changes noted in the last `within_s`, oldest first. Never raises: whoever asks has something more urgent."""
    now = time.time() if now is None else now
    try:
        with open(os.path.join(run_dir, VERSIONS)) as f:
            got = json.load(f)["changes"]
        return [c for c in got if 0 <= now - c["at"] <= within_s and all(isinstance(c[k], str) for k in ("tool", "from", "to"))]  # fmt: skip
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return []


def words(c: dict) -> str:
    return f"{c['tool']} {c['from']} to {c['to']}"


def add(run_dir: str, key: str, what: str, did: str, held: bool | None, by: str) -> dict:
    """Appends one line and returns it. Raises OSError when it cannot be written; a caller that must go on suppresses it."""
    now = time.time()
    line = {"id": uuid.uuid4().hex, "at": stamp(now), "key": key, "what": what, "did": did, "held": held, "by": by}  # fmt: skip
    if recent := changed(run_dir, now=now):
        line["changed"] = [words(c) for c in recent][-4:]
    os.makedirs(run_dir, mode=0o700, exist_ok=True)
    path = os.path.join(run_dir, FILE)
    lock = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        locked = _lock(lock)  # a trim must not lose what another appends: only its holder trims
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
            f.write(json.dumps(line) + "\n")
        if locked:
            _trim(path, stamp(now - KEEP_S))
    finally:
        os.close(lock)
    return line


def _lock(fd: int) -> bool:
    """False: somebody else kept it all of LOCK_WAIT_S."""
    end = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= end:
                return False
            time.sleep(LOCK_STEP_S)


def _at(line: bytes) -> str:
    try:
        return str(json.loads(line)["at"])
    except (ValueError, KeyError, TypeError, RecursionError):
        return ""  # a torn line: it goes with the next trim


def _trim(path: str, cutoff: str) -> None:
    """Rewritten (a new file, swapped in: a reader sees that and starts over) only when it is too big or its first line too old."""
    with open(path, "rb") as f:
        first = f.readline()
    if os.path.getsize(path) <= MAX_BYTES and _at(first) >= cutoff:
        return
    with open(path, "rb") as f:
        lines = f.readlines()
    recent = max(0, len(lines) - KEEP_LAST)
    kept = [x for n, x in enumerate(lines) if n >= recent or _at(x) >= cutoff]
    size = sum(map(len, kept))
    if size > MAX_BYTES:
        drop = 0
        while size > TRIM_TO:
            size -= len(kept[drop])
            drop += 1
        kept = kept[drop:]
    if len(kept) == len(lines):
        return
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.writelines(kept)
    os.replace(tmp, path)
