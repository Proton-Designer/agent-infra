"""TASK-218: indexer v2 (BRAIN_INDEXER_V2). Strict frontmatter, keep-or-remove on broken YAML, findings, tombstones, hashes,
alias keys, rebuild diff; and flag off = v1."""

from __future__ import annotations

import pytest

from brain import v2
from brain.drive import FakeDrive
from brain.indexer import Indexer
from brain.parser import parse_note
from brain.rebuild_diff import MemoryGraph, build_in_memory, diff
from brain.state import IndexerState
from tests.brain.fakes import FakeGraph

GOOD = "---\ntype: project\nsummary: the good version\n---\nbody [[Other]]\n"


async def make(v2_on: bool = True, folder: str | None = None):
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    parent = drive.add_folder(folder, root) if folder else root
    graph, state = FakeGraph(), await IndexerState.open(":memory:")
    idx = Indexer(drive, graph, state, root, v2=v2_on)
    return drive, root, parent, graph, state, idx


def ops(graph: FakeGraph) -> list[str]:
    return [op for op, _ in graph.log]


def test_strict_frontmatter_is_not_coerced_and_lint_only_warns():
    text = "---\ntitle: 2026-11-26\ntags: [yes, 1.0]\nstatus: wat\nmaturity: core\nverified_at: soon\nowner: ~\nrelations:\n  derived_from: X\n---\nb\n"
    note = parse_note(text, filename="n.md", strict=True)
    assert (
        note.title == "2026-11-26"
        and note.tags == ["yes", "1.0"]
        and note.owner is None
        and not note.broken
    )
    assert note.maturity == "core" and note.verified_at is None
    assert note.schema == ["unknown relation key: derived_from"]
    assert any(w.startswith("status:") for w in note.warnings) and any(
        w.startswith("verified_at") for w in note.warnings
    )
    assert (
        parse_note("---\ntype: decision\n---\n", filename="n.md", strict=True).volatility
        == "stable"
    )
    broken = parse_note("---\nsummary: x\ntags: [a\n---\nb\n", filename="n.md", strict=True)
    assert broken.broken and broken.parse_error and not broken.tags and broken.summary != "x"
    anchors = parse_note("---\na: &x [1]\nb: *x\n---\n", filename="n.md", strict=True)
    assert anchors.broken
    old = parse_note(text, filename="n.md")  # flag off: as before
    assert not old.schema and old.maturity is None and old.volatility is None


def test_alias_keys_and_hashes():
    assert v2.alias_key("  Agent-Infra:  The  “Hub” ") == "agent infra the hub"
    assert v2.alias_key("ＡＢＣ") == "abc" and v2.alias_key("++") == "++"
    assert v2.hashes(GOOD) == v2.hashes("﻿" + GOOD.replace("\n", "\r\n"))
    assert (
        v2.hashes(GOOD)[0] == v2.hashes(GOOD + "more")[0]
        and v2.hashes(GOOD)[1] != v2.hashes(GOOD + "more")[1]
    )


BROKEN = [
    "---\nsummary: [broken\n---\nnew body\n",
    "---\nvisibility: [private\n---\nx",
    "---\nsummary: [x\ndomain: personal/deen\n---\nx",
    '---\n"domain": personal/deen\nsummary: [x\n---\nx',  # eng3 M1: quoted key
    "---\n{title: x, domain: personal/deen\n---\nx",  # eng3 M1: flow style
    "---\n"
    + "k: v\n" * 5000
    + "visibility: private\n---\nx",  # eng3 M2: marker past 16 KB of frontmatter
    "---\nvisibility: private\nsummary: never closed\n",
]


@pytest.mark.parametrize("broken", BROKEN, ids=range(len(BROKEN)))
async def test_frontmatter_that_cannot_be_read_under_personal_removes_the_note_and_leaves_only_an_id(
    broken,
):
    drive, _root, parent, graph, state, idx = await make(
        folder="Personal"
    )  # may hold personal/deen
    nid = drive.add_file("N.md", GOOD, parent)
    await idx.bootstrap()
    drive.edit(nid, broken)
    await idx.poll_once()
    assert nid not in graph.notes and "tombstone" not in ops(graph)
    row = await state.get_file(nid)
    assert (
        row is not None
        and row.private
        and (row.name, row.path, row.title_key, row.domain) == ("", "", "", None)
    )
    found = await state.findings()
    assert all(f["note"] == nid and "deen" not in str(f) and "N.md" not in str(f) for f in found)
    drive.edit(nid, GOOD)  # repaired: indexed again, the finding goes
    await idx.poll_once()
    assert graph.notes[nid][1].summary == "the good version" and await state.findings() == []


SCANNER = (
    "---\ntitle: SECRET title: x\nsummary: SECRETSUMMARY\ntags: [t1]\n---\nbody [[SECRETLINK]]\n"
)


async def test_a_broken_note_stays_a_bare_pointer_with_a_finding():
    drive, _root, parent, graph, state, idx = await make(folder="Business")
    nid = drive.add_file("Plan.md", GOOD, parent)
    await idx.bootstrap()
    drive.edit(nid, SCANNER)
    await idx.poll_once()
    file, note = graph.notes[nid]
    assert (note.title, note.domain, file.path) == ("Plan", "business", "Business/Plan.md")
    assert not (
        note.summary or note.tags or note.aliases or note.links or note.relations or note.status
    )
    (finding,) = await state.findings()
    assert finding["reason"] == "broken frontmatter: ScannerError" and finding["note"] == nid
    drive.touch(nid)
    drive.edit(nid, SCANNER.replace("body", "other body"))
    await idx.poll_once()
    assert [f["reason"] for f in await state.findings()] == ["broken frontmatter: ScannerError"]
    drive.edit(nid, GOOD)
    await idx.poll_once()
    assert graph.notes[nid][1].summary == "the good version" and await state.findings() == []


@pytest.mark.parametrize(
    "folder, text",
    [
        ("Business", "---\ntitle: a: b\nvisibility: private\n---\nx"),
        ("Business", '---\ntitle: a: b\n"visibility": private\n---\nx'),
        ("Business", "---\n{title: x, visibility: private\n---\nx"),
        ("Business", "---\ntitle: a: b\nvisibility : PRIVATE\n"),  # never closed
        ("_Private", SCANNER),
        ("Personal", SCANNER),  # the folder could be narrowed to a restricted domain
    ],
)
async def test_a_broken_note_that_may_be_private_or_of_unknown_domain_stays_absent(folder, text):
    drive, _root, parent, graph, _state, idx = await make(folder=folder)
    nid = drive.add_file("N.md", text, parent)
    await idx.bootstrap()
    assert nid not in graph.notes


@pytest.mark.parametrize(
    "folders", [("Personal", "Deen"), ("Personal", "Deen", "Sub"), ("Deen",), ("Deen", "Sub")]
)
async def test_a_broken_note_inside_a_restricted_folder_stays_absent_with_ids_only(folders):
    drive, root, _parent, graph, state, idx = await make()
    where = root
    for name in folders:
        where = drive.add_folder(name, where)
    nid = drive.add_file("SecretName.md", SCANNER, where)
    healthy = drive.add_file("Fine.md", GOOD, where)
    await idx.bootstrap()
    assert nid not in graph.notes and healthy in graph.notes  # healthy ones are indexed as before
    (finding,) = await state.findings()
    assert finding["note"] == nid and finding["reason"].startswith(
        "broken frontmatter: ScannerError"
    )
    assert "SecretName" not in str(finding) and "SECRET" not in str(finding)


async def test_lint_lists_ids_only_and_proposes_a_quoted_header_never_the_body(tmp_path):
    from brain import lint, proposals

    drive, root, parent, *_ = await make(folder="Business")
    one = drive.add_file("One.md", SCANNER, parent)
    two = drive.add_file(
        "Two.md", "---\nsummary: [broken\n---\nx", parent
    )  # quoting repairs this too
    nested = drive.add_file("Three.md", "---\nrelations:\n  a: b: c\n---\nx", parent)
    drive.add_file("Good.md", GOOD, parent)
    hidden = drive.add_file(
        "H.md", '---\ntitle: a: b\n"visibility": private\n---\nx', parent
    )  # may be private
    drive.add_file(
        "P.md", "---\ntitle: a: b\nvisibility: private\n---\nx", parent
    )  # private: not even listed
    found, indexer = await lint.find(drive, root)
    by_id = {b.drive_id: b for b in found}
    assert (
        set(by_id) == {one, two, nested, hidden}
        and by_id[one].indexed
        and not by_id[hidden].indexed
    )
    assert "SECRET" not in str(found)
    db = str(tmp_path / "proposals.db")
    done = await lint.propose(drive, indexer, found, db)
    assert done[one] == "proposed" and done[two] == "proposed"
    assert done[nested].startswith("fix by hand")
    assert done[hidden].startswith("fix by hand: may be private")
    ops_by_note = {p["note_id"]: p["ops"][0] for p in proposals.rows(db)}
    assert ops_by_note[one] == {
        "op": "edit_note",
        "old_text": "title: SECRET title: x",
        "new_text": 'title: "SECRET title: x"',
    }
    assert set(ops_by_note) == {one, two}
    fixed = SCANNER.replace(ops_by_note[one]["old_text"], ops_by_note[one]["new_text"])
    assert not parse_note(fixed, filename="One.md", strict=True).broken
    assert fixed.split("---\n")[2] == SCANNER.split("---\n")[2]  # the body, byte for byte
    again = await lint.propose(drive, indexer, found, db)
    assert again[one] == "already waiting" and len(proposals.rows(db)) == 2


async def test_a_private_note_that_can_no_longer_be_read_stays_private(monkeypatch):
    from brain.drive import DriveError

    drive, _root, parent, graph, state, idx = await make()
    nid = drive.add_file("N.md", "---\nvisibility: private\n---\nx", parent)
    await idx.bootstrap()

    async def gone(*a, **kw):
        raise DriveError(404, "gone")

    monkeypatch.setattr(drive, "download", gone)
    drive.edit(nid, "---\nvisibility: private\n---\ny")
    await idx.poll_once()
    assert nid not in graph.notes and getattr(await state.get_file(nid), "private", False)


async def test_a_note_turning_private_is_removed_at_once_and_its_findings_go():
    drive, _root, parent, graph, state, idx = await make()
    nid = drive.add_file("N.md", "---\nrelations: {nonsense: X}\n---\nx", parent)
    await idx.bootstrap()
    assert len(await state.findings()) == 1
    drive.edit(nid, content="---\nvisibility: private\n---\nx")
    await idx.poll_once()
    assert nid not in graph.notes and await state.findings() == [] and "tombstone" not in ops(graph)
    drive.trash(nid)
    await idx.poll_once()
    assert "tombstone" not in ops(graph)  # a private note never leaves a marker


async def test_trash_leaves_a_tombstone_only_with_the_flag():
    for flag in (True, False):
        drive, _root, parent, graph, _state, idx = await make(flag)
        nid = drive.add_file("N.md", GOOD, parent)
        await idx.bootstrap()
        drive.trash(nid)
        await idx.poll_once()
        assert nid not in graph.notes and ("tombstone" in ops(graph)) is flag


async def test_same_content_in_new_bytes_is_only_touched():
    drive, _root, parent, graph, _state, idx = await make()
    nid = drive.add_file("N.md", GOOD, parent)
    await idx.bootstrap()
    drive.edit(nid, content=GOOD.replace("\n", "\r\n"))
    await idx.poll_once()
    assert ops(graph).count("upsert") == 1 and ops(graph).count("touch") == 1


async def test_switching_the_flag_rebuilds_once():
    drive, root, parent, graph, state, idx = await make(False)
    drive.add_file("N.md", GOOD, parent)
    await idx.load()
    await idx.poll_once()
    on = Indexer(drive, graph, state, root, v2=True)
    await on.load()
    await on.poll_once()
    assert ops(graph).count("clear_all") == 2
    again = Indexer(drive, graph, state, root, v2=True)
    await again.load()
    await again.poll_once()
    assert ops(graph).count("clear_all") == 2


async def test_rebuild_in_memory_is_a_pure_function_and_the_diff_names_ids_and_fields_only():
    drive, root, parent, *_ = await make()
    a = drive.add_file("Alpha.md", "---\nsummary: secretsummary\n---\n[[Beta]]", parent)
    b = drive.add_file("Beta.md", GOOD, parent)
    one, two = await build_in_memory(drive, root, True), await build_in_memory(drive, root, True)
    live = ({k: dict(v) for k, v in one.notes.items()}, set().union(*one.edges.values()))
    assert diff(live, two) == []
    live[0][a]["summary"] = "something else"
    del live[0][b]
    out = "\n".join(diff(live, two))
    assert f"differs: {a}: summary" in out and f"missing from the live graph: {b}" in out
    assert "secretsummary" not in out and "Beta" not in out
    assert isinstance(one, MemoryGraph)


async def test_neo4j_calls_of_v2_are_fixed_text_and_v1_upsert_is_untouched():
    from brain import cypher as c
    from brain.graph import Neo4jGraph
    from tests.brain.test_graph_cypher import FakeDriver, _file, _note

    for strict in (False, True):
        driver = FakeDriver()
        graph = Neo4jGraph(driver, strict=strict)  # type: ignore[arg-type]
        await graph.upsert_note(_file(), _note(maturity="core", aliases=["N."]))
        sent = [q for q, _ in driver.log]
        assert (c.DELETE_TOMBSTONE in sent) is strict
        props = next(p["props"] for q, p in driver.log if q == c.MERGE_NOTE)
        keys = next(p["keys"] for q, p in driver.log if q == c.LINK_KEYS)
        assert ("maturity" in props) is strict and ("n" in keys) is strict


async def test_the_live_diff_never_opens_the_indexer_state_and_only_reads_the_graph(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from brain import rebuild_diff, service

    drive, root, parent, *_ = await make()
    drive.add_file("Alpha.md", GOOD, parent)
    built = await build_in_memory(drive, root, True)
    calls: list[str] = []

    class LiveGraph:  # anything but these two would raise: the diff writes nothing
        async def snapshot(self):
            calls.append("snapshot")
            return {k: dict(v) for k, v in built.notes.items()}, set().union(*built.edges.values())

        async def close(self):
            calls.append("close")

    async def no_state(path: str):
        assert path == ":memory:", "the live state file was opened"
        return await real_open(path)

    real_open = IndexerState.open
    state_file = tmp_path / "indexer.db"
    state_file.write_bytes(b"the running indexer's own state")
    before = state_file.stat()
    monkeypatch.setattr(rebuild_diff.IndexerState, "open", no_state)
    monkeypatch.setattr(service, "open_drive", lambda settings: drive)
    monkeypatch.setattr(service, "load_graph", lambda settings: LiveGraph())
    settings = SimpleNamespace(
        root_folder_id=root, indexer_v2=True, abstract=False, state_path=str(state_file)
    )
    assert await rebuild_diff.run_live(settings) == []
    assert calls == ["snapshot", "close"]
    assert state_file.read_bytes() == b"the running indexer's own state"
    assert state_file.stat().st_mtime_ns == before.st_mtime_ns
    assert sorted(x.name for x in tmp_path.iterdir()) == ["indexer.db"]
