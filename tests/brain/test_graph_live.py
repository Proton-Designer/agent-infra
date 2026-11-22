"""Neo4j behaviour on a real database. Skipped (with the reason) unless one is available:
  * NEO4J_TEST_URI (+ NEO4J_TEST_USER / NEO4J_TEST_PASSWORD) pointing at a DISPOSABLE database
    (these tests wipe every brain node), or
  * Docker plus `testcontainers[neo4j]` (image pinned below).
Written against the documented semantics; not yet executed (no Docker on the Mini: NU-2)."""

from __future__ import annotations

import os
import shutil
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from brain.cypher import ALLOWED_REL_TYPES
from brain.graph import Neo4jGraph
from brain.model import DriveFile, GenericRelation, Link, ParsedNote
from brain.ports import IndexerRun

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
    if shutil.which("docker") is None:
        pytest.skip("no NEO4J_TEST_URI and Docker is not installed (NU-2)")
    neo = pytest.importorskip("testcontainers.neo4j", reason="testcontainers[neo4j] not installed")
    with neo.Neo4jContainer(IMAGE) as c:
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
    assert [i["id"] for i in inc] == ["b1", "b1"] or [i["id"] for i in inc] == ["b1"]
    await g.delete_note("b1")
    assert await rows(g, "MATCH (x:Note {drive_id:'b1'}) RETURN x") == []
    assert {r["name"] for r in await rows(g, "MATCH (s:Stub) RETURN s.name AS name")} == {
        "beta",
        "bee",
    }
    assert await rows(g, "MATCH (k:NoteKey) RETURN k") == []  # orphan lookup keys are cleaned up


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
