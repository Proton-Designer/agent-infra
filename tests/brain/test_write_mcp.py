"""TASK-160: the brain_write MCP server's guards, on a fake Drive (no Google calls)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from brain.write_mcp import DOC_MIME, FOLDER_MIME, Writer, WriteRefused, build_server, doc_markdown

ROOT = "ROOTFOLDER0001"
INBOX, AGENTS, SUB, OUTSIDE_DIR = (
    "INBOXFOLDER001",
    "AGENTSFOLDER01",
    "SUBFOLDER00001",
    "OUTSIDEFOLDER1",
)
DOC, MD, DEEP, OUT, PDF, TRASHED = (
    "DOCFILE0000001",
    "MDFILE00000001",
    "DEEPFILE000001",
    "OUTFILE0000001",
    "PDFFILE0000001",
    "TRASHEDFILE001",
)


class FakeWriteDrive:
    def __init__(self) -> None:
        self.t = 0
        self.files: dict[str, dict[str, Any]] = {}
        self.text: dict[str, str] = {}
        self.calls: list[tuple] = []
        for fid, name, parent in (
            (ROOT, "Atlas", "ELSEWHERE00001"),
            (INBOX, "_Inbox", ROOT),
            (AGENTS, "_Agents", ROOT),
            (SUB, "sub", INBOX),
            (OUTSIDE_DIR, "private-stuff", "ELSEWHERE00001"),
        ):
            self._add(fid, name, FOLDER_MIME, parent)
        self._add(DOC, "A doc", DOC_MIME, INBOX, "---\n\n## type: note\n\nbody")
        self._add(MD, "a.md", "text/markdown", INBOX, "# a")
        self._add(DEEP, "deep.md", "text/markdown", SUB, "# deep")
        self._add(OUT, "out.md", "text/markdown", OUTSIDE_DIR, "# out")
        self._add(PDF, "x.pdf", "application/pdf", INBOX, "")
        self._add(TRASHED, "t.md", "text/markdown", INBOX, "# t")
        self.files[TRASHED]["trashed"] = True

    def _add(self, fid: str, name: str, mime: str, parent: str, text: str = "") -> None:
        self.t += 1
        self.files[fid] = {
            "id": fid, "name": name, "mimeType": mime, "parents": [parent], "trashed": False,
            "modifiedTime": f"2026-11-24T10:00:{self.t:02d}.000Z",
            "capabilities": {"canEdit": True, "canRename": True, "canMoveItemWithinDrive": True},
        }  # fmt: skip
        self.text[fid] = text

    def _touch(self, fid: str) -> dict[str, Any]:
        self.t += 1
        self.files[fid]["modifiedTime"] = f"2026-11-24T11:00:{self.t:02d}.000Z"
        return dict(self.files[fid])

    def get(self, file_id: str) -> dict[str, Any]:
        if file_id not in self.files:
            raise KeyError(file_id)
        return json.loads(json.dumps(self.files[file_id]))

    def read_text(self, file_id: str, mime: str, cap: int) -> str:
        return self.text[file_id][: cap * 4]

    def update_content(self, file_id: str, markdown: str, mime: str) -> dict[str, Any]:
        self.calls.append(("update", file_id, markdown, mime))
        self.text[file_id] = markdown
        return self._touch(file_id)

    def rename(self, file_id: str, name: str) -> dict[str, Any]:
        self.calls.append(("rename", file_id, name))
        self.files[file_id]["name"] = name
        return self._touch(file_id)

    def move(self, file_id: str, add_parent: str, remove_parent: str) -> dict[str, Any]:
        self.calls.append(("move", file_id, add_parent, remove_parent))
        self.files[file_id]["parents"] = [add_parent]
        return self._touch(file_id)


@pytest.fixture
def fx(tmp_path):
    d = FakeWriteDrive()
    return d, Writer(d, root_id=ROOT, log_path=str(tmp_path / "logs" / "brain-write.log"))


def mt(d: FakeWriteDrive, fid: str) -> str:
    return d.files[fid]["modifiedTime"]


def test_atlas_guard_refuses_outside_and_allows_nested(fx):
    d, w = fx
    assert w.note_info(DEEP)["title"] == "deep.md"  # nested two folders down
    for op in (
        lambda: w.note_info(OUT),
        lambda: w.update_note(OUT, "# x", mt(d, OUT)),
        lambda: w.rename_note(OUT, "new"),
        lambda: w.move_note(OUT, AGENTS),
    ):
        with pytest.raises(WriteRefused, match="not inside the Atlas"):
            op()
    # the destination of a move must be inside Atlas too
    with pytest.raises(WriteRefused, match="destination is not inside"):
        w.move_note(MD, OUTSIDE_DIR)
    assert not [c for c in d.calls]  # nothing was written
    # ids that are not Drive ids, unknown files, trashed files, folders, the root itself
    for bad in ("../etc", "a b", "x"):
        with pytest.raises(WriteRefused, match="not a Drive id"):
            w.note_info(bad)
    with pytest.raises(WriteRefused, match="cannot read"):
        w.note_info("NOSUCHFILE00001")
    with pytest.raises(WriteRefused, match="trash"):
        w.note_info(TRASHED)
    with pytest.raises(WriteRefused, match="folders are not notes"):
        w.note_info(INBOX)


def test_update_md_and_doc_paths_keep_their_type_and_log(fx, tmp_path):
    d, w = fx
    old = mt(d, MD)
    r = w.update_note(MD, "# new\n", old)
    assert d.calls[-1] == ("update", MD, "# new\n", "text/markdown") and r["modifiedTime"] != old
    old = mt(d, DOC)
    w.update_note(DOC, "---\ntype: note\ntags: [a, b]\n---\n\n# T\n\nbody\n", old)
    sent = d.calls[-1]
    assert sent[3] == DOC_MIME and sent[2].startswith(
        "type: note\n\ntags: [a, b]\n\n# T"
    )  # the fence became key: value paragraphs
    lines = [
        json.loads(x) for x in (tmp_path / "logs" / "brain-write.log").read_text().splitlines()
    ]
    assert [x["tool"] for x in lines] == ["update_note", "update_note"]
    assert (
        lines[1]["file_id"] == DOC
        and lines[1]["title"] == "A doc"
        and lines[1]["old_modified"] == old
        and lines[1]["new_modified"]
    )


def test_doc_markdown_leaves_non_headers_alone():
    assert doc_markdown("# no front\n") == "# no front\n"
    odd = "---\ntags:\n  - a\n---\n\nbody"
    assert doc_markdown(odd) == odd  # an indented list is not a plain header
    assert doc_markdown("---\na: 1\n---\nbody") == "a: 1\n\nbody"


def test_stale_modified_time_and_bad_bodies_are_refused(fx):
    d, w = fx
    stale = mt(d, MD)
    w.update_note(MD, "# one", stale)
    with pytest.raises(WriteRefused, match="changed since you read it"):
        w.update_note(MD, "# two", stale)
    assert d.text[MD] == "# one"
    for md in ("", "   \n"):
        with pytest.raises(WriteRefused, match="empty"):
            w.update_note(MD, md, mt(d, MD))
    with pytest.raises(WriteRefused, match="expected_modified_time"):
        w.update_note(MD, "# x", "yesterday")
    with pytest.raises(WriteRefused, match="larger than"):
        w.update_note(MD, "x" * 1_000_001, mt(d, MD))
    with pytest.raises(WriteRefused, match="only Google Docs"):
        w.update_note(PDF, "# x", mt(d, PDF))
    d.files[MD]["capabilities"]["canEdit"] = False
    with pytest.raises(WriteRefused, match="canEdit=false"):
        w.update_note(MD, "# x", mt(d, MD))


def test_rename_and_move_rules(fx):
    d, w = fx
    assert w.rename_note(MD, "  Better   title ")["title"] == "Better title"
    for bad in ("", "a/b", "x" * 201, "a\\b"):
        with pytest.raises(WriteRefused):
            w.rename_note(MD, bad)
    assert w.move_note(MD, AGENTS)["parents"] == [AGENTS] and d.calls[-1] == (
        "move",
        MD,
        AGENTS,
        INBOX,
    )
    assert w.move_note(MD, INBOX)["parents"] == [INBOX]  # and back
    with pytest.raises(WriteRefused, match="already in that folder"):
        w.move_note(MD, INBOX)
    with pytest.raises(WriteRefused, match="not a live folder"):
        w.move_note(MD, DOC)
    d.files[MD]["parents"] = [INBOX, AGENTS]
    with pytest.raises(WriteRefused, match="exactly one parent"):
        w.move_note(MD, SUB)


def test_parent_loops_and_missing_ancestors_do_not_hang_or_pass(fx):
    d, w = fx
    d.files[INBOX]["parents"] = [SUB]  # SUB -> INBOX -> SUB loop, never reaching Atlas
    d.files[SUB]["parents"] = [INBOX]
    with pytest.raises(WriteRefused, match="not inside the Atlas"):
        w.note_info(DEEP)


def test_server_exposes_exactly_the_four_tools_and_refusals_are_data(fx):
    d, w = fx
    mcp = build_server(w)

    async def go():
        names = sorted(t.name for t in await mcp.list_tools())
        out = await mcp.call_tool("note_info", {"file_id": OUT})
        ok = await mcp.call_tool("rename_note", {"file_id": MD, "new_title": "via mcp"})
        return names, out, ok

    names, out, ok = asyncio.run(go())
    assert names == [
        "move_note",
        "note_info",
        "rename_note",
        "update_note",
    ]  # no create, trash, delete, share or permission tool
    assert "refused" in str(out) and "Atlas" in str(out)
    assert "via mcp" in str(ok) and d.files[MD]["name"] == "via mcp"
