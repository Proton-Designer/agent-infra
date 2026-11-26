"""Reading the findings table of the indexer's state db (TASK-226). Findings hold ids, kinds and hashes only."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

STATES = ("open", "dismissed", "resolved")


def read(
    path: str, kind: str | None = None, state: str = "open", limit: int = 500
) -> list[dict[str, Any]]:
    """[] when there is no state db or it has no findings table yet. Opened read only."""
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    db = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
    try:
        sql = "SELECT id, kind, note, state, first_seen, last_seen FROM findings WHERE state=?"
        args: list[Any] = [state]
        if kind:
            sql, args = sql + " AND kind=?", [*args, kind]
        rows = db.execute(sql + " ORDER BY kind, first_seen, id LIMIT ?", (*args, limit)).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        db.close()
    return [
        {"id": i, "kind": k, "notes": note.split(), "state": s, "first_seen": f, "last_seen": last}
        for i, k, note, s, f, last in rows
    ]


def counts(path: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for f in read(path, limit=100_000):
        out[f["kind"]] = out.get(f["kind"], 0) + 1
    return out


async def visible(reader: Any, access: Any, found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only findings whose EVERY note this caller may see: a finding must not tell that a hidden note exists."""
    seen: dict[str, bool] = {}
    out = []
    for f in found:
        for drive_id in f["notes"]:
            if drive_id not in seen:
                seen[drive_id] = await reader.pointer(access, drive_id) is not None
        if f["notes"] and all(seen[i] for i in f["notes"]):
            out.append(f)
    return out
