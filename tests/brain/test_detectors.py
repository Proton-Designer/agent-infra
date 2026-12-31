"""TASK-226: deterministic health checks over metadata, dismissals tied to evidence, and no finding that reveals a hidden note."""

from __future__ import annotations

import datetime as dt

import pytest

from brain import detectors, findings
from brain.drive import FakeDrive
from brain.indexer import Indexer
from brain.mcp.access import from_introspection
from brain.state import IndexerState
from hub.agents.service import create_permanent
from tests.brain.fakes import FakeGraph
from tests.brain.mcp_fakes import FakeReader, N
from tests.brain.test_mcp_server import open_stack, parse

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
    "g": note(title="Quarterly report", type="x"),
    "h": note(title="Quarterly reports", type="x"),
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


def listed(path: str, state: str = "open") -> list:
    got = findings.read(path, state=state)
    assert got is not None
    return got


async def test_findings_follow_the_graph_and_a_dismissal_lasts_until_the_evidence_changes(tmp_path):
    graph, state = FakeGraph(), await IndexerState.open(str(tmp_path / "s.db"))
    path = str(tmp_path / "s.db")
    graph.view = ({"a": note(size=30_000)}, [])
    await detectors.run(graph, state, ["oversize"], NOW)
    (one,) = listed(path)
    assert one["notes"] == ["a"] and findings.counts(path) == {"oversize": 1}
    assert await state.dismiss_finding(one["id"]) and not await state.dismiss_finding("nope")
    await detectors.run(graph, state, ["oversize"], NOW)
    assert listed(path) == []
    await state.reset()  # a rebuild keeps what a person dismissed
    await detectors.run(graph, state, ["oversize"], NOW)
    assert listed(path) == [] and len(listed(path, state="dismissed")) == 1
    graph.view = ({"a": note(size=90_000)}, [])
    await detectors.run(graph, state, ["oversize"], NOW)
    assert [f["id"] for f in listed(path)] != [one["id"]] and len(listed(path)) == 1
    graph.view = ({"a": note(size=10)}, [])
    await detectors.run(graph, state, ["oversize"], NOW)
    assert listed(path) == []
    absent = str(tmp_path / "absent.db")
    assert findings.read(absent) is None and findings.counts(absent) is None
    (tmp_path / "junk.db").write_text("not a database" * 100)
    assert findings.read(str(tmp_path / "junk.db")) is None


async def test_a_finding_is_listed_only_to_someone_who_sees_every_note_in_it():
    reader = FakeReader([N("v", "V", "business/x"), N("h", "H", "personal/deen")])
    access = from_introspection(
        {"agent_id": "a", "tier": "external", "scopes": ["brain:read:business"]}
    )
    assert access is not None
    found = [{"notes": ["v"]}, {"notes": ["h"]}, {"notes": ["v", "h"]}, {"notes": ["gone"]}]
    assert await findings.visible(reader, access, found) == [{"notes": ["v"]}]
    # who sees every domain also gets findings about notes that are not indexed
    admin = from_introspection({"agent_id": "r", "tier": "owner", "scopes": ["brain:admin"]})
    assert admin is not None and await findings.visible(reader, admin, found) == found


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


async def test_an_idle_poll_reads_no_graph_and_a_batch_with_a_change_does(tmp_path):
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    nid = drive.add_file("N.md", "body", root)
    graph, state = FakeGraph(), await IndexerState.open(":memory:")
    reads, view = [], graph.detector_view

    async def counted():
        reads.append(1)
        return await view()

    graph.detector_view = counted
    idx = Indexer(drive, graph, state, root, detectors=True)
    await idx.bootstrap()
    first = len(reads)
    await idx.poll_once()
    assert first == 1 and len(reads) == first
    drive.edit(nid, "changed")
    await idx.poll_once()
    assert len(reads) == first + 1
    await state.set("detectors_full_at", "2000-01-01T00:00:00+00:00")  # the daily pass is due
    await idx.poll_once()
    assert len(reads) == first + 2


@pytest.mark.parametrize("exists", [False, True])
async def test_the_tools_say_when_they_cannot_look_instead_of_listing_nothing(tmp_path, exists):
    path = str(tmp_path / "state.db")
    if exists:
        await (await IndexerState.open(path)).close()
    async with open_stack(tmp_path, state_path=path) as st:
        made = await create_permanent(
            st.hub.state.db, None, id="root", kind="human", tier="owner",
            scopes=["brain:admin", "brain:read"], allow_owner=True,
        )  # fmt: skip
        async with st.session(made.token) as s:
            got = parse(await s.call_tool("brain_findings", {}))
            doc = parse(await s.call_tool("brain_doctor", {}))
    if exists:
        assert got["findings"] == [] and "unavailable" not in got and doc["findings_open"] == {}
    else:
        assert got["findings"] is None and "state db" in got["unavailable"]
        assert doc["findings_open"] is None and "state db" in doc["findings_unavailable"]


# ------------------------------------------------------------------ the audit's made-up cases (items 6 and 15)
def pair(first: str, second: str, **other) -> bool:
    notes = {"a": note(title=first), "b": note(title=second, **other)}
    return bool(list(detectors.near_duplicate(notes, [], NOW)))


@pytest.mark.parametrize(
    ("first", "second", "other"),
    [
        ("Pricing strategy", "Pricing strategy", {}),
        ("Pricing strategy", "Pricing strategies", {}),
        ("Offer design notes", "Notes on offer design", {}),
        ("Pricing strategy", "Pricing strategy", {"type": "concept"}),
        ("Pricing strategy", "Pricing strategy", {"domain": "personal"}),
        ("Onboarding checklist", "Onboarding checklst", {}),  # a typo, as before
        ("2026-11 Journal", "Journal 2026-11", {}),  # the same month twice
    ],
)
def test_the_same_thing_filed_twice_is_found(first, second, other):
    assert pair(first, second, **other)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("2026-11 Journal", "2026-12 Journal"),
        ("Journal November 2026", "Journal December 2026"),
        ("Quarterly report 2025", "Quarterly report 2026"),
        ("Pricing strategy", "Hiring strategy"),
        ("Status", "Statue of Liberty"),
    ],
)
def test_a_dated_series_and_two_things_are_not_duplicates(first, second):
    assert not pair(first, second)


@pytest.mark.parametrize("status", [None, "", "draft", "active"])
def test_a_note_that_calls_itself_superseded_is_found_whatever_it_says_of_its_status(status):
    notes = {"a": note(status=status, summary="Superseded by the new plan")}
    assert [f.notes for f in detectors.stale_marker(notes, [], NOW)] == [("a",)]


@pytest.mark.parametrize("status", ["superseded", "archived"])
def test_a_note_already_marked_as_gone_is_not_reported_again(status):
    notes = {"a": note(status=status, summary="Superseded by the new plan")}
    assert not list(detectors.stale_marker(notes, [], NOW))
