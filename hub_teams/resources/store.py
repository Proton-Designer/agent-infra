"""`resources.json` in the supervisor's folder: written whole and swapped in, never longer than the hub takes."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

FILE = "resources.json"
LOCK = "resources.lock"
DID = "did.jsonl"  # one line {at, what, freed, practice} for each thing an acting step did or would have done
MAX_DID = 8
FRESH_S = 180.0  # older than this: the panel says "not known since", and the supervisor samples itself again
MAX_BYTES = 8192  # the health report it travels in is refused past 16 KB


def _shorter(key: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row less: the oldest of what was done, else the smallest. The "others" row stays and takes what an owner's row held,
    so the sum still holds."""
    if key == "did":  # oldest first: the newest is the one worth showing
        return rows[1:]
    if len(rows) < 2 or rows[-1].get("owner") != "others":
        return rows[:-1]
    *kept, gone, others = rows
    return [
        *kept,
        {
            **others,
            "bytes": others["bytes"] + gone["bytes"],
            "procs": others["procs"] + gone["procs"],
        },
    ]


def dump(doc: dict[str, Any]) -> str:
    """The document as text, the smallest rows dropped until it fits."""
    doc = dict(doc)
    while len(text := json.dumps(doc, separators=(",", ":"))) > MAX_BYTES:
        longest = max(("leftovers", "owners", "did"), key=lambda k: len(doc.get(k) or []))
        if not doc.get(longest):
            break
        doc[longest] = _shorter(longest, doc[longest])
    return text


def did(folder: Path) -> list[dict[str, Any]]:
    """The newest lines of what was done, oldest first; a line that cannot be read is passed over."""
    try:
        with (folder / DID).open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 16384))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            d = json.loads(line)
            out.append({"at": str(d["at"])[:40], "what": str(d["what"])[:80], "freed": int(d.get("freed") or 0), "practice": d.get("practice") is not False})  # fmt: skip
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return out[-MAX_DID:]


def write(folder: Path, doc: dict[str, Any]) -> None:
    tmp = folder / f"{FILE}.tmp"
    tmp.write_text(dump(doc))
    os.replace(tmp, folder / FILE)


def load(folder: Path) -> dict[str, Any] | None:
    try:
        d = json.loads((folder / FILE).read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("v") == 1 else None


def fresh(folder: Path, now: float) -> bool:
    """The resources program wrote lately: it is the one sampler then."""
    doc = load(folder)
    try:
        at = datetime.fromisoformat(doc["at"]).timestamp()  # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        return False
    return now - at <= FRESH_S


@contextlib.contextmanager
def only_one(folder: Path) -> Iterator[bool]:
    """False when another copy already runs: two would write over each other."""
    with open(folder / LOCK, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
