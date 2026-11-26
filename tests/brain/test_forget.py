"""A note that is trashed, moved under _Private or turned private leaves no finding and no usage row, with every combination of
the indexer's flags (the nightly job writes findings, and brain-mcp usage rows, whatever the indexer's own flags say)."""

from __future__ import annotations

import sqlite3

import pytest

from brain.drive import FakeDrive
from brain.indexer import Indexer
from brain.state import IndexerState
from brain.usage import UsageLog
from tests.brain.fakes import FakeGraph


def used(path: str, drive_id: str) -> bool:
    db = sqlite3.connect(path)
    try:
        reads = db.execute("SELECT 1 FROM reads WHERE drive_id=?", (drive_id,)).fetchone()
        hits = db.execute("SELECT ids || read || query FROM searches").fetchall()
        return bool(reads) or any(drive_id in h[0] or "secret words" in h[0] for h in hits)
    finally:
        db.close()


@pytest.mark.parametrize("how", ["trash", "into_private_folder", "turns_private"])
@pytest.mark.parametrize("v2", [False, True])
@pytest.mark.parametrize("detectors", [False, True])
async def test_a_note_that_goes_away_is_forgotten_whatever_the_flags(tmp_path, how, v2, detectors):
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    private = drive.add_folder("_Private", root)
    nid = drive.add_file("N.md", "body", root)
    graph, state = FakeGraph(), await IndexerState.open(":memory:")
    log_path = str(tmp_path / "usage.db")
    idx = Indexer(drive, graph, state, root, v2=v2, detectors=detectors, usage_db=log_path)
    await idx.bootstrap()
    log = UsageLog(log_path)
    log.record("w", "search_notes", {"query": "secret words"}, {"results": [{"drive_id": nid}]})
    log.record("w", "read_note", {"drive_id": nid}, {})
    log.close()
    await state.add_finding("orphan", nid, "e", "2026-11-26T00:00:00Z")
    await state.add_finding("near_duplicate", f"other {nid}", "e", "2026-11-26T00:00:00Z")
    assert used(log_path, nid) and len(await state.findings()) >= 2
    if how == "trash":
        drive.trash(nid)
    elif how == "into_private_folder":
        drive.move(nid, private)
    else:
        drive.edit(nid, "---\nvisibility: private\n---\nx")
    await idx.poll_once()
    assert nid not in graph.notes
    assert [f for f in await state.findings() if nid in f["note"]] == []
    assert not used(log_path, nid)
    await state.close()
