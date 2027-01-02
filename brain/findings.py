"""Reading the findings table of the indexer's state db (TASK-226). Findings hold ids, kinds and hashes only.

brain-mcp faces the network, so it only READS that db (TASK-239 review). What a person dismisses there is kept in a small db of its
own (finding ids and a time, nothing else), which every reading here lays over the findings."""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from brain.parser import domain_for, in_restricted

STATES = ("open", "dismissed", "resolved")
_ID = re.compile(r"^[0-9a-f]{24}$")
# said instead of an empty list: "nothing found" and "cannot look" are different answers
UNAVAILABLE = (
    "no findings store here: the indexer's state db is missing or has no findings table "
    "(BRAIN_STATE_PATH; the indexer fills it with BRAIN_DETECTORS=1 or BRAIN_INDEXER_V2=1)"
)


def dismissals_path(state_path: str) -> str:
    """BRAIN_DISMISSALS_DB, else `dismissals.db` beside the indexer's state db."""
    return os.environ.get("BRAIN_DISMISSALS_DB") or str(
        Path(state_path).expanduser().with_name("dismissals.db")
    )


def _dismissed(state_path: str) -> set[str]:
    p = Path(dismissals_path(state_path)).expanduser()
    if not p.is_file():
        return set()
    db = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
    try:
        return {r[0] for r in db.execute("SELECT id FROM dismissed")}
    except sqlite3.DatabaseError:
        return set()
    finally:
        db.close()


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
        sql = (
            "SELECT id, kind, note, state, first_seen, last_seen FROM findings WHERE state IN (?,?)"
        )
        # a dismissal kept beside the db turns an `open` row into a `dismissed` one
        args: list[Any] = [state, "open" if state == "dismissed" else state]
        if kind:
            sql, args = sql + " AND kind=?", [*args, kind]
        rows = db.execute(sql + " ORDER BY kind, first_seen, id", args).fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        if db is not None:
            db.close()
    gone = _dismissed(path)
    out = []
    for i, k, note, s, first, last in rows:
        shown = "dismissed" if s == "open" and i in gone else s
        if shown == state:
            out.append(
                {"id": i, "kind": k, "notes": note.split(), "state": shown, "first_seen": first, "last_seen": last}
            )  # fmt: skip
    return out[:limit]


# what a pass should take first: what misleads a reader, then what is hard to find, then what only somebody else may decide
WORST_FIRST = ("dead_link", "stale_abstract", "stale_marker", "orphan", "exporter_only", "oversize")


def worklist(state_path: str, limit: int = 10) -> dict[str, Any] | None:
    """The librarian's open findings, worst first and oldest first within a kind, each with its notes' titles. A finding about a
    private or restricted note (or one the index cannot place) is not listed, only counted. None: no findings store here."""
    found = read(state_path, limit=100_000)
    if found is None:
        return None
    titles = _open_titles(state_path)
    rank = {k: n for n, k in enumerate(WORST_FIRST)}
    found.sort(key=lambda f: (rank.get(f["kind"], len(rank)), f["first_seen"], f["id"]))
    shown = [f for f in found if f["notes"] and all(n in titles for n in f["notes"])]
    counts: dict[str, int] = {}
    for f in shown:
        counts[f["kind"]] = counts.get(f["kind"], 0) + 1
    return {
        "findings": [
            {"kind": f["kind"], "since": f["first_seen"], "notes": [{"id": n, "title": titles[n]} for n in f["notes"]]}
            for f in shown[:limit]
        ],
        "open_by_kind": counts,
        "not_listed": len(found) - len(shown),
    }  # fmt: skip


def _open_titles(state_path: str) -> dict[str, str]:
    """{drive id: title} of the notes the librarian may be told of: indexed, not private, not in a restricted domain."""
    db = sqlite3.connect(f"file:{Path(state_path).expanduser()}?mode=ro", uri=True, timeout=2)
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(files)")}
        domain = "domain" if "domain" in cols else "NULL"
        rows = db.execute(f"SELECT id, name, path, private, {domain} FROM files").fetchall()  # noqa: S608 (fixed names)
    finally:
        db.close()
    return {
        i: name.removesuffix(".md")
        for i, name, path, private, dom in rows
        if not private and path and not in_restricted(domain_for(path)) and not in_restricted(dom or "")
    }  # fmt: skip


def dismiss(state_path: str, finding_id: str) -> bool:
    """Hide one OPEN finding until its evidence changes (the id holds the evidence hash). Writes only the dismissals db."""
    if not _ID.match(finding_id):
        return False
    found = read(state_path, limit=100_000)
    if found is None or finding_id not in {f["id"] for f in found}:
        return False
    p = Path(dismissals_path(state_path)).expanduser()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(p, os.O_CREAT | os.O_RDWR, 0o600))
        db = sqlite3.connect(p, timeout=5)
    except (OSError, sqlite3.DatabaseError):
        return False
    try:
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS dismissed (id TEXT PRIMARY KEY, at TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO dismissed(id, at) VALUES (?,?)",
                (finding_id, datetime.now(UTC).isoformat(timespec="seconds")),
            )
        return True
    except sqlite3.DatabaseError:
        return False
    finally:
        db.close()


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
