"""TASK-180: the Jarvis folder write scope. Fake Drive: ids and parents only; nothing here calls Google."""

from __future__ import annotations

import json
from typing import Any

import pytest

from brain.jarvis_memory import CreateUnavailable, JarvisMemory, JarvisRefused

FOLDER = "application/vnd.google-apps.folder"
ATLAS, AGENTS, JARVIS = "atlas000000", "agents00000", "jarvis00000"


class FakeDrive:
    def __init__(self) -> None:
        self.files: dict[str, dict[str, Any]] = {}
        self.text: dict[str, str] = {}
        self.n = 0
        for fid, name, parent in [
            (ATLAS, "Atlas", None),
            (AGENTS, "_Agents", ATLAS),
            (JARVIS, "Jarvis", AGENTS),
        ]:
            self.add(fid, name, parent, FOLDER)
        self.add("otherfolder0", "Business", ATLAS, FOLDER)
        self.add(
            "fakejarvis0", "Jarvis", "otherfolder0", FOLDER
        )  # a folder NAMED Jarvis, elsewhere in Atlas
        self.add("outside0000", "Outside", None, FOLDER)
        self.add("outjarvis00", "Jarvis", "outside0000", FOLDER)

    def add(
        self, fid: str, name: str, parent: str | None, mime: str = "text/markdown", text: str = ""
    ) -> str:
        self.files[fid] = {
            "id": fid,
            "name": name,
            "mimeType": mime,
            "parents": [parent] if parent else [],
            "modifiedTime": "2026-11-25T01:00:00.000Z",
            "md5Checksum": "m",
        }
        self.text[fid] = text
        return fid

    def get(self, file_id: str) -> dict[str, Any]:
        if file_id not in self.files:
            raise KeyError(file_id)
        return dict(self.files[file_id])

    def list_children(self, parent_id: str) -> list[dict[str, Any]]:
        return [dict(f) for f in self.files.values() if parent_id in f["parents"]]

    def read_full(self, file_id: str, mime: str) -> str:
        return self.text[file_id]

    def update_content(self, file_id: str, markdown: str, mime: str) -> dict[str, Any]:
        self.text[file_id] = markdown
        self.files[file_id]["modifiedTime"] = f"2026-11-25T02:00:0{self.n}.000Z"
        self.n += 1
        return dict(self.files[file_id])


class FakeCreator:
    def __init__(self, drive: FakeDrive) -> None:
        self.d = drive
        self.calls: list[tuple[str, str, str]] = []

    def create_folder(self, parent_id: str, name: str) -> dict[str, Any]:
        self.calls.append(("folder", parent_id, name))
        return self.d.get(self.d.add(f"new{len(self.calls):08d}", name, parent_id, FOLDER))

    def create_note(self, parent_id: str, name: str, text: str) -> dict[str, Any]:
        self.calls.append(("note", parent_id, name))
        return self.d.get(self.d.add(f"new{len(self.calls):08d}", name, parent_id, text=text))


@pytest.fixture
def rig(tmp_path):
    d = FakeDrive()
    c = FakeCreator(d)
    jm = JarvisMemory(d, c, root_id=JARVIS, atlas_id=ATLAS, log_path=str(tmp_path / "w.log"))
    return d, c, jm, tmp_path


def test_create_inside_jarvis_by_ancestry_at_any_depth(rig):
    d, _, jm, _ = rig
    mem = jm.create_folder(JARVIS, "Memory")["id"]
    deep = jm.create_folder(mem, "Playbooks")["id"]
    n = jm.create_note(deep, "Edge.md", "hello")
    assert n["parents"] == [deep] and d.text[n["id"]] == "hello"


@pytest.mark.parametrize(
    "parent", ["otherfolder0", "fakejarvis0", "outside0000", "outjarvis00", ATLAS, AGENTS]
)
def test_create_outside_jarvis_is_refused_even_for_a_folder_named_jarvis(rig, parent):
    _, c, jm, _ = rig
    with pytest.raises(JarvisRefused, match="not inside"):
        jm.create_note(parent, "x.md", "t")
    with pytest.raises(JarvisRefused):
        jm.create_folder(parent, "x")
    assert c.calls == []


def test_a_jarvis_folder_outside_atlas_is_not_a_valid_root(rig):
    d, c, _, tmp = rig
    jm = JarvisMemory(d, c, root_id="outjarvis00", atlas_id=ATLAS, log_path=str(tmp / "w.log"))
    with pytest.raises(JarvisRefused):
        jm.create_note("outjarvis00", "x.md", "t")
    with pytest.raises(JarvisRefused):
        jm.tree()


@pytest.mark.parametrize("name", ["", "a/b", "..", " x", "x\n", "a" * 200, "a\\b"])
def test_bad_names_refused(rig, name):
    _, c, jm, _ = rig
    with pytest.raises(JarvisRefused):
        jm.create_note(JARVIS, name, "t")
    assert c.calls == []


def test_no_creator_means_queue_not_create(rig):
    d, _, _, tmp = rig
    jm = JarvisMemory(d, None, root_id=JARVIS, atlas_id=ATLAS, log_path=str(tmp / "w.log"))
    with pytest.raises(CreateUnavailable):
        jm.create_note(JARVIS, "x.md", "t")


def test_update_and_read_only_inside_jarvis(rig):
    d, _, jm, _ = rig
    inside = d.add("inside00000", "Core.md", JARVIS, text="a")
    outside = d.add("outside1111", "Other.md", "otherfolder0", text="b")
    assert jm.read(inside)["text"] == "a"
    jm.update(inside, "A2")
    assert d.text[inside] == "A2"
    for fn in (lambda: jm.read(outside), lambda: jm.update(outside, "x")):
        with pytest.raises(JarvisRefused):
            fn()
    assert d.text[outside] == "b"


def test_update_refuses_when_drive_changed_since_read(rig):
    d, _, jm, _ = rig
    f = d.add("inside00000", "Core.md", JARVIS, text="a")
    with pytest.raises(JarvisRefused, match="changed in Drive"):
        jm.update(f, "x", expected_modified="1999-01-01T00:00:00.000Z")
    assert d.text[f] == "a"
    jm.update(f, "x", expected_modified=d.files[f]["modifiedTime"])


def test_folders_are_not_notes_and_trash_is_refused(rig):
    d, _, jm, _ = rig
    with pytest.raises(JarvisRefused, match="folders"):
        jm.update(JARVIS, "x")
    t = d.add("trashed0000", "Old.md", JARVIS)
    d.files[t]["trashed"] = True
    with pytest.raises(JarvisRefused, match="trash"):
        jm.read(t)


def test_tree_lists_paths_under_the_root_only(rig):
    d, _, jm, _ = rig
    mem = d.add("mem00000000", "Memory", JARVIS, FOLDER)
    d.add("core0000000", "Core.md", mem, text="c")
    d.add("elsewhere000", "Nope.md", "otherfolder0")
    assert [e["path"] for e in jm.tree()] == ["Memory", "Memory/Core.md"]


def test_every_write_is_logged(rig):
    d, _, jm, tmp = rig
    f = d.add("inside00000", "Core.md", JARVIS, text="a")
    jm.update(f, "b")
    jm.create_note(JARVIS, "N.md", "t")
    lines = (tmp / "w.log").read_text().splitlines()
    assert [json.loads(x)["tool"] for x in lines] == ["jarvis_update", "jarvis_create_note"]


def test_shortcuts_and_binaries_are_refused(rig):
    d, _, jm, _ = rig
    for i, mime in enumerate(
        ["application/vnd.google-apps.shortcut", "image/png", "application/pdf"]
    ):
        f = d.add(f"odd{i}0000000", "x", JARVIS, mime, "z")
        with pytest.raises(JarvisRefused, match="not a text note"):
            jm.read(f)
        with pytest.raises(JarvisRefused):
            jm.update(f, "y")
