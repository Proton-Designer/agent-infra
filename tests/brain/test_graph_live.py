"""Neo4j behaviour on a real database. Skipped (with the reason) unless one is available:
* NEO4J_TEST_URI (+ NEO4J_TEST_USER / NEO4J_TEST_PASSWORD) pointing at a DISPOSABLE database
  (these tests wipe every brain node), or
* a Docker daemon plus `testcontainers[neo4j]` (image pinned below); colima's and Docker Desktop's sockets are found by
  themselves (tests/docker_env.py)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from brain.cypher import ALLOWED_REL_TYPES
from brain.graph import Neo4jGraph
from brain.model import DriveFile, GenericRelation, Link, ParsedNote
from brain.ports import IndexerRun
from tests import docker_env

IMAGE = "neo4j:2026.10"


@pytest.fixture(scope="module")
def connection() -> Iterator[tuple[str, str, str]]:
    uri = os.environ.get("NEO4J_TEST_URI")
    if uri:
        yield (
            uri,
            os.environ.get("NEO4J_TEST_USER", "neo4j"),
            os.environ["NEO4J_TEST_PASSWORD"],
        )
        return
    if reason := docker_env.unreachable_reason():
        pytest.skip(f"no NEO4J_TEST_URI and {reason}")
    neo = pytest.importorskip("testcontainers.neo4j", reason="testcontainers[neo4j] not installed")
    # small on purpose: Neo4j takes its sizes from the machine, and a Docker machine of 2 GB that other jobs share ran out of memory
    box = neo.Neo4jContainer(IMAGE)
    box.with_env("NEO4J_server_memory_heap_initial__size", "128m")
    box.with_env("NEO4J_server_memory_heap_max__size", "256m")
    box.with_env("NEO4J_server_memory_pagecache_size", "64m")
    with box as c:
        yield c.get_connection_url(), "neo4j", c.password


@pytest.fixture
async def g(connection) -> AsyncIterator[Neo4jGraph]:
    graph = Neo4jGraph.connect(*connection)
    await graph.ensure_schema()
    await graph.clear_all()
    yield graph
    await graph.clear_all()
    await graph.close()


async def rows(g: Neo4jGraph, cypher: str, **params: Any) -> list[dict[str, Any]]:
    async with g._driver.session() as s:  # noqa: SLF001
        result = await s.run(cypher, **params)  # type: ignore[arg-type]
        return await result.data()


def f(drive_id: str, name: str = "x.md", **kw: Any) -> DriveFile:
    return DriveFile(
        drive_id=drive_id, name=name, mime_type="text/markdown", path=f"Business/{name}",
        folder_id="fold", **kw,
    )  # fmt: skip


def n(title: str, **kw: Any) -> ParsedNote:
    return ParsedNote(title=title, slug=title.lower(), domain="business", **kw)


async def test_upsert_creates_node_edges_and_is_idempotent(g):
    note = n("Alpha", tags=["t1", "t2"], aliases=["A"], summary="sum", summary_source="explicit")
    for _ in range(2):  # replaying a batch converges to the same graph
        await g.upsert_note(f("a1"), note)
    got = await rows(g, "MATCH (x:Note {drive_id:'a1'}) RETURN x")
    assert len(got) == 1 and got[0]["x"]["title"] == "Alpha" and got[0]["x"]["domain"] == "business"
    assert not any(k in got[0]["x"] for k in ("body", "text", "content"))
    edges = await rows(
        g, "MATCH (:Note {drive_id:'a1'})-[r]->(m) RETURN type(r) AS t, count(*) AS c"
    )
    assert {e["t"]: e["c"] for e in edges} == {
        "HAS_TAG": 2,
        "IN_FOLDER": 1,
        "IN_DOMAIN": 1,
        "HAS_KEY": 2,
    }


async def test_old_outgoing_edges_are_replaced(g):
    await g.upsert_note(f("a1"), n("Alpha", links=[Link("X", 1)], tags=["old"]))
    await g.upsert_note(f("a1"), n("Alpha", links=[Link("Y", 3)], tags=["new"]))
    links = await rows(
        g, "MATCH (:Note {drive_id:'a1'})-[r:LINKS_TO]->(s) RETURN s.name AS name, r.count AS c"
    )
    assert links == [{"name": "y", "c": 3}]
    tags = await rows(g, "MATCH (:Note {drive_id:'a1'})-[:HAS_TAG]->(t) RETURN t.name AS name")
    assert [t["name"] for t in tags] == ["new"]


async def test_stub_is_adopted_by_title_and_alias_then_restored_on_delete(g):
    await g.upsert_note(f("a1"), n("Alpha", links=[Link("Beta", 1), Link("Bee", 1)]))
    assert {r["name"] for r in await rows(g, "MATCH (s:Stub) RETURN s.name AS name")} == {
        "beta",
        "bee",
    }
    await g.upsert_note(f("b1"), n("Beta", aliases=["Bee"]))  # title AND alias adopt both stubs
    assert await rows(g, "MATCH (s:Stub) RETURN s") == []
    inc = await rows(
        g, "MATCH (:Note {drive_id:'a1'})-[r:LINKS_TO]->(t:Note) RETURN t.drive_id AS id"
    )
    assert [i["id"] for i in inc] == ["b1", "b1"]  # one edge per name used: title and alias
    await g.delete_note("b1")
    assert await rows(g, "MATCH (x:Note {drive_id:'b1'}) RETURN x") == []
    assert {r["name"] for r in await rows(g, "MATCH (s:Stub) RETURN s.name AS name")} == {
        "beta",
        "bee",
    }
    keys = await rows(g, "MATCH (k:NoteKey) RETURN k.key AS key")
    assert [k["key"] for k in keys] == ["alpha"]  # b1's lookup keys are gone, a1's remains


async def test_link_resolution_is_case_insensitive_and_never_self(g):
    await g.upsert_note(f("b1"), n("Beta"))
    await g.upsert_note(f("a1"), n("Alpha", links=[Link("BETA", 1)]))
    t = await rows(
        g, "MATCH (:Note {drive_id:'a1'})-[:LINKS_TO]->(t) RETURN labels(t) AS l, t.drive_id AS id"
    )
    assert t == [{"l": ["Note"], "id": "b1"}]


async def test_relations_use_the_whitelist_and_unknown_keys_become_relates(g):
    await g.upsert_note(f("v1"), n("Ventures"))
    note = n(
        "Alpha", relations={"PART_OF": ["Ventures"], "OWNER": ["Ayman"]},
        generic_relations=[GenericRelation("mentors", "Kareem")],
    )  # fmt: skip
    await g.upsert_note(f("a1"), note)
    types = {r["t"] for r in await rows(g, "MATCH ()-[r]->() RETURN DISTINCT type(r) AS t")}
    assert types <= ALLOWED_REL_TYPES and {"PART_OF", "OWNER", "RELATES"} <= types
    rel = await rows(
        g, "MATCH (:Note {drive_id:'a1'})-[r:RELATES]->(s) RETURN r.kind AS k, s.name AS name"
    )
    assert rel == [{"k": "mentors", "name": "kareem"}]


async def test_resolve_stubs_merges_waiting_stubs(g):
    await g.upsert_note(f("a1"), n("Alpha", links=[Link("Gamma", 2)]))
    # a note appears by a path that doesn't adopt stubs itself (e.g. restored out of band)
    await rows(
        g,
        "CREATE (c:Note {drive_id:'c1', title:'Gamma'}) MERGE (k:NoteKey {key:'gamma'}) MERGE (c)-[:HAS_KEY]->(k)",
    )
    assert await g.resolve_stubs() == 1
    moved = await rows(
        g,
        "MATCH (:Note {drive_id:'a1'})-[r:LINKS_TO]->(t:Note) RETURN t.drive_id AS id, r.count AS c",
    )
    assert moved == [{"id": "c1", "c": 2}]
    assert await rows(g, "MATCH (s:Stub) RETURN s") == []


async def test_folders_runs_and_clear_all(g):
    await g.upsert_folder("root", "Brain", "", None)
    await g.upsert_folder("fold", "Business", "Business", "root")
    up = await rows(
        g, "MATCH (:Folder {drive_id:'fold'})-[:IN_FOLDER]->(p:Folder) RETURN p.drive_id AS id"
    )
    assert up == [{"id": "root"}]
    await g.record_run(
        IndexerRun(id="r1", kind="poll", started_at="t0", finished_at="t1", changes=3)
    )
    assert (await rows(g, "MATCH (r:IndexerRun {id:'r1'}) RETURN r.changes AS c")) == [{"c": 3}]
    await g.delete_folder("fold")
    assert await rows(g, "MATCH (x:Folder {drive_id:'fold'}) RETURN x") == []
    await g.clear_all()
    assert await rows(g, "MATCH (x) RETURN count(x) AS c") == [{"c": 0}]


async def test_title_beats_alias_and_newest_duplicate_wins_with_ambiguity_flag(g):
    old = f("d1", modified_time="2026-01-01T00:00:00Z")
    new = f("d2", modified_time="2026-06-01T00:00:00Z")
    await g.upsert_note(old, n("Dup"))
    await g.upsert_note(new, n("Dup"))  # same title: the more recently modified note wins
    await g.upsert_note(f("src"), n("Src", links=[Link("Dup", 1)]))
    got = await rows(
        g,
        "MATCH (:Note {drive_id:'src'})-[r:LINKS_TO]->(t:Note) RETURN t.drive_id AS id, r.ambiguous AS amb",
    )
    assert got == [{"id": "d2", "amb": True}]
    warn = await rows(g, "MATCH (x:Note {drive_id:'src'}) RETURN x.link_warnings AS w")
    assert warn == [{"w": ["ambiguous_link: dup"]}]
    # a note whose ALIAS equals another note's title never beats the real title
    await g.upsert_note(f("al", modified_time="2027-01-01T00:00:00Z"), n("Other", aliases=["Dup"]))
    await g.upsert_note(f("src"), n("Src", links=[Link("Dup", 1)]))
    got = await rows(
        g, "MATCH (:Note {drive_id:'src'})-[:LINKS_TO]->(t:Note) RETURN t.drive_id AS id"
    )
    assert got == [{"id": "d2"}]


async def test_later_duplicate_repoints_existing_links_and_rename_makes_stubs(g):
    await g.upsert_note(f("a", modified_time="2026-01-01T00:00:00Z"), n("Topic"))
    await g.upsert_note(f("src"), n("Src", links=[Link("Topic", 1)]))
    await g.upsert_note(f("b", modified_time="2026-09-01T00:00:00Z"), n("Topic"))  # newer duplicate
    got = await rows(
        g,
        "MATCH (:Note {drive_id:'src'})-[r:LINKS_TO]->(t:Note) RETURN t.drive_id AS id, r.ambiguous AS amb",
    )
    assert got == [{"id": "b", "amb": True}]
    await g.upsert_note(f("b", modified_time="2026-09-02T00:00:00Z"), n("Renamed"))  # lost the name
    got = await rows(
        g, "MATCH (:Note {drive_id:'src'})-[:LINKS_TO]->(t) RETURN labels(t) AS l, t.drive_id AS id"
    )
    assert got == [{"l": ["Note"], "id": "a"}] or got == [{"l": ["Stub"], "id": None}]


async def test_stub_privacy_domain_on_edges_and_sums_and_orphan_tags(g):
    await g.upsert_note(
        f("p1"),
        ParsedNote(
            title="Private", domain="personal/health", links=[Link("Secret", 2)], tags=["x"]
        ),
    )
    r = await rows(
        g, "MATCH (:Note {drive_id:'p1'})-[r:LINKS_TO]->(s:Stub) RETURN s.name AS n, r.domain AS d"
    )
    assert r == [{"n": "secret", "d": "personal/health"}]
    await g.upsert_note(
        f("p1"),
        ParsedNote(
            title="Private", domain="personal/health", links=[Link("Secret", 2), Link("S", 3)]
        ),
    )
    await g.upsert_note(
        f("s1"), n("Secret", aliases=["S"])
    )  # title and alias both adopt the waiting stubs
    c = await rows(
        g,
        "MATCH (:Note {drive_id:'p1'})-[r:LINKS_TO]->(:Note {drive_id:'s1'}) "
        "RETURN r.key AS k, r.count AS c ORDER BY k",
    )
    assert c == [{"k": "s", "c": 3}, {"k": "secret", "c": 2}]  # one edge per name; counts kept
    assert await rows(g, "MATCH (t:Tag {name:'x'}) RETURN t") == []  # dropped tag is gone


async def test_counts_are_the_restore_drill_yardstick_and_wipe_empties_them(g):
    await g.upsert_note(f("a1"), n("Alpha", links=[Link("Beta", 1)], tags=["t"]))
    await g.upsert_note(f("b1"), n("Beta"))
    c = await g.counts()
    assert c["notes"] == 2 and c["links"] >= 3 and c["embedded"] == 0 and c["suggested"] == 0
    assert await g.counts() == c  # stable: nothing random in it
    assert await g.note_count() == c["notes"] > 0  # what brain/refill.py asks after every poll
    await g.clear_all()  # what `brain wipe --yes` runs
    assert await g.counts() == {"notes": 0, "links": 0, "embedded": 0, "suggested": 0}
    assert await g.note_count() == 0
