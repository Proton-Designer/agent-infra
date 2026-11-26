"""Reading the findings table of the indexer's state db (TASK-226). Findings hold ids, kinds and hashes only."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

STATES = ("open", "dismissed", "resolved")
# said instead of an empty list: "nothing found" and "cannot look" are different answers
UNAVAILABLE = (
    "no findings store here: the indexer's state db is missing or has no findings table "
    "(BRAIN_STATE_PATH; the indexer fills it with BRAIN_DETECTORS=1 or BRAIN_INDEXER_V2=1)"
)


def read(
    path: str, kind: str | None = None, state: str = "open", limit: int = 500
) -> list[dict[str, Any]] | None:
    """None when there is no state db or it has no findings table yet. Opened read only."""
    p = Path(path).expanduser()
    if not p.is_file():
        return None
    db = None
    try:
        db = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
        sql = "SELECT id, kind, note, state, first_seen, last_seen FROM findings WHERE state=?"
        args: list[Any] = [state]
        if kind:
            sql, args = sql + " AND kind=?", [*args, kind]
        rows = db.execute(sql + " ORDER BY kind, first_seen, id LIMIT ?", (*args, limit)).fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        if db is not None:
            db.close()
    return [
        {"id": i, "kind": k, "notes": note.split(), "state": s, "first_seen": f, "last_seen": last}
        for i, k, note, s, f, last in rows
    ]


def counts(path: str) -> dict[str, int] | None:
    found = read(path, limit=100_000)
    if found is None:
        return None
    out: dict[str, int] = {}
    for f in found:
        out[f["kind"]] = out.get(f["kind"], 0) + 1
    return out


async def visible(reader: Any, access: Any, found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only findings whose EVERY note this caller may see: a finding must not tell that a hidden note exists.
    A caller who sees every domain also gets findings about notes that are not in the graph (that is what
    "frontmatter does not parse; not indexed" is about)."""
    if access.all_domains:
        return found
    seen: dict[str, bool] = {}
    out = []
    for f in found:
        for drive_id in f["notes"]:
            if drive_id not in seen:
                seen[drive_id] = await reader.pointer(access, drive_id) is not None
        if f["notes"] and all(seen[i] for i in f["notes"]):
            out.append(f)
    return out
