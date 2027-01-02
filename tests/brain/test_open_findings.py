"""The librarian's worklist: the indexer's open findings, worst first, never one about a note it may not be told of."""

from __future__ import annotations

import sqlite3

from brain import findings
from brain.state import SCHEMA


def store(tmp_path, notes, found):
    path = tmp_path / "indexer.db"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.execute("ALTER TABLE files ADD COLUMN domain TEXT")
    for i, name, where, private, domain in notes:
        db.execute("INSERT INTO files(id, name, path, title_key, private, domain) VALUES (?,?,?,?,?,?)", (i, name, where, name, private, domain))  # fmt: skip
    for n, (kind, note, since, state) in enumerate(found):
        db.execute("INSERT INTO findings(id, kind, note, evidence_hash, state, first_seen, last_seen) VALUES (?,?,?,?,?,?,?)", (f"{n:024x}", kind, note, "e", state, since, since))  # fmt: skip
    db.commit()
    db.close()
    return str(path)


def test_worst_first_oldest_first_and_hidden_notes_are_only_counted(tmp_path):
    notes = [
        ("a", "Shelf.md", "Build/Shelf.md", 0, None),
        ("b", "Door.md", "Build/Door.md", 0, "build"),
        ("d", "Quiet.md", "Personal/Deen/Quiet.md", 0, None),
        ("e", "Other.md", "Notes/Other.md", 0, "personal/deen"),
        ("p", "", "", 1, None),
    ]
    found = [
        ("oversize", "a", "2026-01-01", "open"),
        ("stale_abstract", "b", "2026-01-03", "open"),
        ("stale_abstract", "a", "2026-01-02", "open"),
        ("dead_link", "b", "2026-01-09", "open"),
        ("orphan", "a", "2026-01-01", "resolved"),
        ("dead_link", "d", "2026-01-01", "open"),
        ("orphan", "e", "2026-01-01", "open"),
        ("schema", "p", "2026-01-01", "open"),
        ("orphan", "gone", "2026-01-01", "open"),
    ]
    path = store(tmp_path, notes, found)
    got = findings.worklist(path, limit=3)
    assert got is not None
    assert [(f["kind"], f["notes"][0]["title"]) for f in got["findings"]] == [
        ("dead_link", "Door"),
        ("stale_abstract", "Shelf"),
        ("stale_abstract", "Door"),
    ]
    assert got["open_by_kind"] == {"dead_link": 1, "stale_abstract": 2, "oversize": 1}
    assert got["not_listed"] == 4
    assert "Quiet" not in str(got) and "Other" not in str(got)
    assert findings.worklist(str(tmp_path / "none.db")) is None
