"""One decision (brain/visibility.py), asked through every caller: the indexer in both modes, read_note's live re-check, the
write guard's audience check and the proposal applier. A case where they differ is the bug this table exists to catch."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from brain import link_suggest, proposals, visibility, write_guard
from brain.drive import FakeDrive
from brain.indexer import Indexer
from brain.mcp import tools
from brain.mcp.access import domain_visible, from_introspection
from brain.state import IndexerState
from brain.write_mcp import DOC_MIME, FOLDER_MIME, Writer
from tests.brain.fakes import FakeGraph
from tests.brain.mcp_fakes import FakeSource
from tests.brain.test_write_mcp import ROOT, FakeWriteDrive


def head(*lines: str) -> str:
    return "---\n" + "\n".join(lines) + "\n---\nbody\n"


CASES = {
    "plain": ("Business", head("summary: s")),
    "personal plain": ("Personal", head("summary: s")),
    "narrowed to deen": ("Personal", head("domain: personal/deen")),
    "domain as a list": ("Personal", head("domain: [personal/deen]")),
    "domain list of two": ("Personal", head("domain: [a, b]")),
    "domain outside the folder": ("Personal", head("domain: business/x")),
    "domain with bad characters": ("Personal", head("domain: 'personal:deen'")),
    "domain given twice": ("Personal", head("domain: personal/deen", "Domain: personal")),
    "domain in capitals only": ("Personal", head("Domain: personal/deen")),
    "private": ("Business", head("visibility: private")),
    "private, quoted key, broken": ("Business", head("title: a: b", '"visibility": private')),
    "broken": ("Business", head("title: a: b")),
    "broken in Personal": ("Personal", head("title: a: b")),
    "broken in deen": ("Personal/Deen", head("title: a: b")),
    "never closed": ("Business", "---\nvisibility: private\n"),
    "private folder": ("_Private", head("summary: s")),
    "in deen": ("Personal/Deen", head("summary: s")),
    "deen declared elsewhere": ("Business", head("domain: personal/deen")),
}


async def indexed(folder: str, text: str, v2: bool, doc: bool):
    drive, graph, state = FakeDrive(), FakeGraph(), await IndexerState.open(":memory:")
    root = where = drive.add_folder("Brain")
    for name in folder.split("/"):
        where = drive.add_folder(name, where)
    nid = drive.add_doc("Note", text, where) if doc else drive.add_file("Note.md", text, where)
    await Indexer(drive, graph, state, root, v2=v2).bootstrap()
    await state.close()
    return graph.notes[nid][1] if nid in graph.notes else None


def in_write_drive(folder: str, text: str, doc: bool):
    drive = FakeWriteDrive()
    where = ROOT
    for i, name in enumerate(folder.split("/")):
        fid = f"TABLEFOLDER{i:03d}"
        drive._add(fid, name, FOLDER_MIME, where)  # noqa: SLF001
        where = fid
    drive._add("TABLENOTE00001", "Note.md", DOC_MIME if doc else "text/markdown", where)  # noqa: SLF001
    drive.text["TABLENOTE00001"] = text
    return drive


async def read_live(folder: str, text: str, doc: bool = False) -> bool:
    """read_note's own re-check, for a caller who sees everything, of a pointer indexed before the note became `text`."""
    admin = from_introspection(
        {"agent_id": "a", "tier": "owner", "scopes": ["brain:admin", "brain:read_content"]}
    )
    assert admin is not None
    ptr = {"drive_id": "n", "folder_id": "fold-n", "path": f"{folder}/Note.md", "domain": "x", "mime_type": DOC_MIME if doc else "text/markdown",
           "title": "Note"}  # fmt: skip

    class Reader:
        async def pointer(self, access, drive_id):
            return ptr

    source = FakeSource({"n": text})
    if doc:
        source.docs = {"n": (text, text)}  # exported, not downloaded
    state = SimpleNamespace(reader=Reader(), source=source, usage=None, reindexer=None)
    try:
        await tools._live_note(state, admin, "n")  # noqa: SLF001
    except tools.BrainError as e:
        assert e.status == 404
        return False
    return True


@pytest.mark.parametrize("case", CASES)
async def test_every_caller_gives_the_same_answer(case, tmp_path):
    folder, text = CASES[case]
    v1, v2 = await indexed(folder, text, False, False), await indexed(folder, text, True, False)
    shown = v1 is not None and v2 is not None
    assert await read_live(folder, text) is shown, "read_note"
    name = "Note.md"
    hidden = write_guard.audience(text, name, folder.split("/"))[0]
    assert hidden is not shown, "write guard"
    drive = in_write_drive(folder, text, False)
    writer = Writer(drive, root_id=ROOT, log_path=str(tmp_path / "w.log"))
    seen = proposals._seen_now(writer, "TABLENOTE00001")  # noqa: SLF001
    # the applier is the strictest: also no restricted domain and no header it cannot read
    expected = shown and v2 is not None and not v2.broken and not visibility.restricted(v2.domain)
    assert (seen is not None) is expected, "applier"
    if seen is not None and v2 is not None:
        assert seen[2].domain == v2.domain


@pytest.mark.parametrize(
    "folder, text",
    [
        ("Business", "visibility: private\n\nbody"),
        ("Business", "# T\n\n**visibility**: private\n"),
        ("Business", "words\n"),
    ],
)
async def test_a_google_doc_gets_the_same_answer(folder, text, tmp_path):
    v1, v2 = await indexed(folder, text, False, True), await indexed(folder, text, True, True)
    shown = v1 is not None and v2 is not None
    assert await read_live(folder, text, doc=True) is shown, "read_note"
    assert write_guard.audience(text, "Note", [folder], doc=True)[0] is not shown
    writer = Writer(
        in_write_drive(folder, text, True), root_id=ROOT, log_path=str(tmp_path / "w.log")
    )
    assert (proposals._seen_now(writer, "TABLENOTE00001") is not None) is shown  # noqa: SLF001


def test_may_name_never_gives_a_reader_of_the_source_a_note_they_may_not_see():
    domains = ["inbox", "business", "business/mhb", "business/other", "personal", "personal/health", "personal/deen",
               "deen", "system:agents"]  # fmt: skip
    grants = [d for d in domains if ":" not in d]
    allowed = 0
    for source in domains:
        for target in domains:
            if not link_suggest.may_name(source, target):
                continue
            allowed += 1
            for grant in grants:
                reader = from_introspection(
                    {"agent_id": "r", "tier": "external", "scopes": [f"brain:read:{grant}"]}
                )
                assert reader is not None
                if domain_visible(reader, source):
                    assert domain_visible(reader, target), (source, target, grant)
    assert link_suggest.may_name("business", "business/mhb") and not link_suggest.may_name(
        "business/mhb", "business"
    )
    assert allowed >= 8
