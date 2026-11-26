"""TASK-231: frontmatter `domain:` only narrows, so content that cannot be read must never widen a note. A Deen note
in Personal/ stays personal/deen or is not indexed at all; the same for v1 (live) and v2."""

from __future__ import annotations

import pytest

from brain.drive import DriveError, FakeDrive
from brain.indexer import Indexer
from brain.mcp.access import domain_visible, from_introspection
from brain.state import FolderRow, IndexerState
from tests.brain.fakes import FakeGraph

DEEN = "---\ndomain: personal/deen\n---\nbody\n"
BIG = "x" * 1_100_000
# holds `personal` but was never granted Deen
OUTSIDER = from_introspection(
    {"agent_id": "a", "tier": "external", "scopes": ["brain:read:personal"]}
)
BOTH = pytest.mark.parametrize("v2", [False, True], ids=["v1", "v2"])


async def make(v2: bool, folder: str = "Personal"):
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    parent = drive.add_folder(folder, root)
    graph, state = FakeGraph(), await IndexerState.open(":memory:")
    return drive, parent, graph, state, Indexer(drive, graph, state, root, v2=v2)


def seen_by_outsider(graph: FakeGraph, nid: str) -> bool:
    assert OUTSIDER is not None
    return nid in graph.notes and domain_visible(OUTSIDER, graph.notes[nid][1].domain)


@BOTH
async def test_a_deen_note_over_1mb_keeps_its_domain(v2):
    drive, parent, graph, _state, idx = await make(v2)
    nid = drive.add_file("N.md", DEEN, parent)
    await idx.bootstrap()
    assert graph.notes[nid][1].domain == "personal/deen" and not seen_by_outsider(graph, nid)
    drive.edit(nid, DEEN + BIG)
    await idx.poll_once()
    note = graph.notes[nid][1]
    assert (
        note.domain == "personal/deen" and note.metadata_only and not seen_by_outsider(graph, nid)
    )


@BOTH
async def test_a_failed_download_is_not_indexed_and_is_tried_again(v2, monkeypatch):
    drive, parent, graph, state, idx = await make(v2)
    nid = drive.add_file("N.md", DEEN, parent)
    await idx.bootstrap()
    real = drive.download

    async def gone(*a, **kw):
        raise DriveError(403, "cannotDownload")

    monkeypatch.setattr(drive, "download", gone)
    drive.edit(nid, DEEN + "more")
    await idx.poll_once()
    assert nid not in graph.notes
    found = await state.findings()
    assert [f["note"] for f in found] == [nid] and "N.md" not in str(found)
    monkeypatch.setattr(drive, "download", real)
    drive.touch(nid)  # same bytes: the next change event still re-reads it
    await idx.poll_once()
    assert graph.notes[nid][1].domain == "personal/deen" and await state.findings() == []
    drive.trash(nid)
    await idx.poll_once()
    assert await state.findings() == []


@BOTH
@pytest.mark.parametrize(
    "text",
    [
        "---\ndomain: personal/deen\nsummary: [broken\n---\nx",
        '---\n"domain": personal/deen\nsummary: [x\n---\nx',
        "---\n{title: t, domain: personal/deen\n---\nx",
        "---\ndomain: personal/deen\nnever closed\n",
        "---\nDomain: personal/deen\n---\nx",
        "---\ndomain: deen\n---\nx",
        "---\ndomain: [personal, personal/deen]\n---\nx",
        "---\ndomain: personal/deen\n" + "k: v\n" * 5000 + "---\nx",
        "---\ndomain: personal/deen\n" + "k: v\n" * 5000 + "---\n" + BIG,
        "---\nsummary: [broken\ndomain: personal/deen\n---\n" + BIG,
    ],
    ids=[
        "broken",
        "quoted-key",
        "flow",
        "unclosed",
        "capital-key",
        "short-name",
        "two",
        "huge-fm",
        "huge-fm-big",
        "broken-big",
    ],
)
async def test_a_domain_we_cannot_be_sure_of_never_widens(v2, text):
    drive, parent, graph, _state, idx = await make(v2)
    nid = drive.add_file("N.md", text, parent)
    await idx.bootstrap()
    assert not seen_by_outsider(graph, nid)


@BOTH
async def test_ordinary_personal_notes_and_other_folders_are_unchanged(v2):
    drive, parent, graph, _state, idx = await make(v2)
    plain = drive.add_file("Plain.md", "---\ntype: project\ndomain:\n---\nx", parent)
    big = drive.add_file("Big.md", BIG, parent)
    await idx.bootstrap()
    assert seen_by_outsider(graph, plain) and seen_by_outsider(graph, big)
    drive2, other, graph2, _s, idx2 = await make(v2, "Business")
    odd = drive2.add_file("Odd.md", "---\ndomain: personal/deen\n---\nx", other)
    await idx2.bootstrap()
    assert graph2.notes[odd][1].domain == "business"


@BOTH
async def test_an_unknown_folder_is_not_indexed(v2):
    drive, parent, graph, _state, idx = await make(v2, "Deen")
    nid = drive.add_file("N.md", "x", parent)
    await idx.bootstrap()
    assert nid in graph.notes
    idx.folders[parent] = FolderRow(
        parent, "Deen", "ghost"
    )  # the chain to the brain root is broken
    drive.edit(nid, "y")
    await idx.poll_once()
    assert nid not in graph.notes


@BOTH
async def test_a_doc_too_large_to_export_is_not_indexed_where_it_could_be_deen(v2):
    from brain.docs import EXPORT_CAP

    for folder, there in (("Personal", False), ("Business", True)):
        drive, parent, graph, _state, idx = await make(v2, folder)
        nid = drive.add_doc("Huge", "x" * (EXPORT_CAP + 10), parent)
        await idx.bootstrap()
        assert (nid in graph.notes) is there
