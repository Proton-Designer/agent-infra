"""TASK-226: deterministic health checks over metadata, dismissals tied to evidence, and no finding that reveals a hidden note."""

from __future__ import annotations

import datetime as dt

from brain import detectors, findings
from brain.drive import FakeDrive
from brain.indexer import Indexer
from brain.mcp.access import from_introspection
from brain.state import IndexerState
from tests.brain.fakes import FakeGraph
from tests.brain.mcp_fakes import FakeReader, N

NOW = dt.datetime(2026, 11, 26, tzinfo=dt.UTC)
OLD = "2026-09-01T00:00:00Z"


def note(**kw):
    return {
        "title": "T",
        "type": "note",
        "domain": "business",
        "status": None,
        "summary": "",
        "modified_time": OLD,
        **kw,
    }


NOTES = {
    "a": note(title="Old plan", status="superseded"),
    "b": note(title="Uses old plan"),
    "c": note(title="Uses b"),
    "d": note(title="Nobody", modified_time="2026-11-25T00:00:00Z"),
    "e": note(title="Alone"),
    "f": note(title="This is obsolete now", status="active", size=30_000, review_after="2026-01-01", volatility="volatile"),
    "g": note(title="Quarterly report 2025", type="x"),
    "h": note(title="Quarterly report 2026", type="x"),
}  # fmt: skip
EDGES = [
    ("b", "DEPENDS_ON", "a", None),
    ("c", "PART_OF", "b", None),
    ("c", "LINKS_TO", None, "missing note"),
    ("f", "LINKS_TO", "b", None),
]


def run(kind):
    return {f.notes for f in detectors.CHECKS[kind](NOTES, EDGES, NOW)}


def test_each_check_finds_its_case_and_nothing_else():
    assert run("dead_link") == {("c",)}
    assert run("orphan") == {("e",), ("g",), ("h",)}  # d is too new
    assert run("exporter_only") == {("c",), ("f",)}
    assert (
        run("stale_marker") == {("f",)}
        and run("oversize") == {("f",)}
        and run("review_due") == {("f",)}
    )
    assert run("cascade") == {("a", "b", "c")}  # one and two hops through typed edges only
    assert run("near_duplicate") == {("g", "h")}
    assert set(detectors.CHECKS) == set(detectors.ALL)


async def test_findings_follow_the_graph_and_a_dismissal_lasts_until_the_evidence_changes(tmp_path):
    graph, state = FakeGraph(), await IndexerState.open(str(tmp_path / "s.db"))
    path = str(tmp_path / "s.db")
    graph.view = ({"a": note(size=30_000)}, [])
    await detectors.run(graph, state, ["oversize"], NOW)
    (one,) = findings.read(path)
    assert one["notes"] == ["a"] and findings.counts(path) == {"oversize": 1}
    assert await state.dismiss_finding(one["id"]) and not await state.dismiss_finding("nope")
    await detectors.run(graph, state, ["oversize"], NOW)
    assert findings.read(path) == []
    await state.reset()  # a rebuild keeps what a person dismissed
    await detectors.run(graph, state, ["oversize"], NOW)
    assert findings.read(path) == [] and len(findings.read(path, state="dismissed")) == 1
    graph.view = ({"a": note(size=90_000)}, [])
    await detectors.run(graph, state, ["oversize"], NOW)
    assert [f["id"] for f in findings.read(path)] != [one["id"]] and len(findings.read(path)) == 1
    graph.view = ({"a": note(size=10)}, [])
    await detectors.run(graph, state, ["oversize"], NOW)
    assert findings.read(path) == []
    assert findings.read(str(tmp_path / "absent.db")) == []


async def test_a_finding_is_listed_only_to_someone_who_sees_every_note_in_it():
    reader = FakeReader([N("v", "V", "business/x"), N("h", "H", "personal/deen")])
    access = from_introspection(
        {"agent_id": "a", "tier": "external", "scopes": ["brain:read:business"]}
    )
    assert access is not None
    found = [{"notes": ["v"]}, {"notes": ["h"]}, {"notes": ["v", "h"]}, {"notes": ["gone"]}]
    assert await findings.visible(reader, access, found) == [{"notes": ["v"]}]


async def test_the_indexer_runs_them_only_with_the_flag_and_drops_those_of_a_note_turning_private(
    tmp_path,
):
    for flag in (False, True):
        drive = FakeDrive()
        root = drive.add_folder("Brain")
        nid = drive.add_file("N.md", "body", root)
        graph, state = FakeGraph(), await IndexerState.open(":memory:")
        graph.view = ({nid: note(size=30_000)}, [])
        idx = Indexer(drive, graph, state, root, detectors=flag)
        await idx.bootstrap()
        assert [f["kind"] for f in await state.findings()] == (
            ["oversize", "orphan"][::-1] if flag else []
        )
        graph.view = ({}, [])
        drive.edit(nid, "---\nvisibility: private\n---\nx")
        await idx.poll_once()
        assert await state.findings() == []
