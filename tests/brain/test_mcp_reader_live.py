"""brain-mcp's Neo4jReader against a real Neo4j (same skip rules as test_graph_live.py).
Seeds the graph through Neo4jGraph (so the schema the reader queries is the one the indexer
writes), then checks domain scoping, traversal limits, stubs privacy and ranking on real Cypher."""

from __future__ import annotations

import pytest

from brain.graph import Neo4jGraph
from brain.mcp import scope
from brain.mcp.access import Access
from brain.mcp.reader import Neo4jReader
from brain.model import DriveFile, GenericRelation, Link, ParsedNote
from tests.brain.test_graph_live import connection, g, rows  # noqa: F401  (fixtures)

PUB = Access("pub", "public", False, ("business",), False, False)
LOCAL = Access("loc", "local", True, (), True, False)
ADMIN = Access("adm", "owner", True, (), True, True)


def f(drive_id: str, name: str, path: str, modified: str = "2026-11-01T00:00:00Z") -> DriveFile:
    return DriveFile(
        drive_id=drive_id, name=name, mime_type="text/markdown", path=path, folder_id="fold",
        modified_time=modified, md5=drive_id, size=10,
    )  # fmt: skip


def n(title: str, domain: str, **kw) -> ParsedNote:
    return ParsedNote(title=title, slug=title.lower(), domain=domain, **kw)


@pytest.fixture
async def seeded(g: Neo4jGraph) -> Neo4jReader:  # noqa: F811
    await g.upsert_note(f("p1", "Secret Plan.md", "Personal/Health/Secret Plan.md"),
                        n("Secret Plan", "personal/health", summary="private health plan", tags=["health"],
                          links=[Link("Secret Project", 1), Link("Acme", 1)]))  # fmt: skip
    await g.upsert_note(f("b1", "Acme.md", "Business/MHB/Acme.md", "2026-11-03T00:00:00Z"),
                        n("Acme", "business/mhb", summary="acme client", type="company", tags=["client"],
                          links=[Link("Kareem", 1), Link("Acme Roadmap", 1)],
                          relations={"PART_OF": ["Ventures"]},
                          generic_relations=[GenericRelation("mentors", "Kareem")]))  # fmt: skip
    await g.upsert_note(f("b2", "Kareem.md", "Business/Other/Kareem.md"),
                        n("Kareem", "business/other", summary="partner", type="person", tags=["client"],
                          links=[Link("Secret Plan", 1)]))  # fmt: skip
    await g.upsert_note(
        f("x1", "Lookalike.md", "BusinessX/Foo/Lookalike.md"),
        n("Lookalike", "businessx/foo", summary="acme lookalike not business"),
    )
    await g.upsert_note(f("b3", "Acme Old.md", "Business/MHB/Acme Old.md", "2026-12-01T00:00:00Z"),
                        n("Acme Old", "business/mhb", summary="old acme", status="superseded",
                          tags=["client"]))  # fmt: skip
    await g.upsert_note(f("b4", "Acme v0.md", "Business/MHB/Acme v0.md", "2026-12-02T00:00:00Z"),
                        n("Acme v0", "business/mhb", summary="oldest acme",
                          relations={"SUPERSEDED_BY": ["Acme"]}))  # fmt: skip
    await g.upsert_note(
        f("s1", "Agent Notes.md", "_Agents/Agent Notes.md"), n("Agent Notes", "system:agents")
    )
    await g.resolve_stubs()
    await g.record_run(__import__("brain.ports", fromlist=["IndexerRun"]).IndexerRun(
        id="r1", kind="poll", started_at="2026-11-21T00:00:00Z", finished_at="2026-11-21T00:00:05Z", changes=7))  # fmt: skip
    await rows(g, "CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()")
    return Neo4jReader(g._driver)  # noqa: SLF001


async def test_search_is_domain_scoped_ranks_superseded_last(seeded: Neo4jReader):
    pub = await seeded.search(PUB, "acme", 20, None, [])
    assert {r["drive_id"] for r in pub} == {"b1", "b3", "b4"}  # not x1 (businessx), not personal
    assert [r["superseded"] for r in pub] == [False, True, True]  # current first
    assert {r["drive_id"] for r in await seeded.search(LOCAL, "acme", 20, None, [])} >= {"b1", "x1"}
    assert await seeded.search(PUB, "secret", 20, None, []) == []
    # operators and field syntax in the query are inert
    assert await seeded.search(PUB, 'acme" OR domain:personal ) (', 20, None, []) is not None


async def test_stale_flags_what_is_due_for_review(g: Neo4jGraph, seeded: Neo4jReader):  # noqa: F811
    await rows(
        g,
        "MATCH (n:Note {drive_id: 'b1'}) SET n.review_after = '2020-01-01', n.volatility = 'slow'",
    )
    await rows(
        g,
        "MATCH (n:Note {drive_id: 'b2'}) SET n.review_after = '2020-01-01', n.volatility = 'stable'",
    )
    await rows(g, "MATCH (n:Note {drive_id: 'b3'}) SET n.status = 'needs-verification'")
    await rows(g, "MATCH (n:Note {drive_id: 'b4'}) SET n.review_after = '2999-01-01'")
    flags = {
        r["drive_id"]: r["stale"]
        for r in await seeded.list_notes(LOCAL, None, None, None, None, 50)
    }
    assert [flags[i] for i in ("b1", "b2", "b3", "b4", "x1")] == [True, False, True, False, False]


async def test_pointer_find_and_hidden_looks_missing(seeded: Neo4jReader):
    acme = await seeded.pointer(PUB, "b1")
    assert acme is not None and acme["title"] == "Acme"
    assert await seeded.pointer(PUB, "p1") is None and await seeded.pointer(PUB, "x1") is None
    found = await seeded.find(PUB, None, "ACME")
    assert found is not None and found["drive_id"] == "b1"
    assert await seeded.find(PUB, None, "Secret Plan") is None
    secret = await seeded.pointer(LOCAL, "p1")
    assert secret is not None and secret["domain"] == "personal/health"


async def test_neighbors_backlinks_path_never_cross_into_hidden_domains(seeded: Neo4jReader):
    nb = await seeded.neighbors(PUB, "b2", 3, [], "both", 50)
    ids = {x["id"] for x in nb["nodes"]}
    assert "p1" not in ids and "b2" in ids  # Kareem links to Secret Plan (hidden): not shown
    assert all(e["to"] != "p1" and e["from"] != "p1" for e in nb["edges"])
    full = await seeded.neighbors(LOCAL, "b2", 1, [], "both", 50)
    assert "p1" in {x["id"] for x in full["nodes"]}
    bl = await seeded.backlinks(PUB, "b2", 20)
    assert {r["drive_id"] for r in bl} == {"b1"}
    assert await seeded.path(PUB, "b1", "b2", 4) is not None
    assert await seeded.path(PUB, "b1", "p1", 4) is None  # endpoint hidden
    via = await seeded.path(LOCAL, "b1", "p1", 4)
    assert via and [x["drive_id"] for x in via["nodes"]][0] == "b1"


async def test_stubs_are_filtered_by_the_linking_notes_domain(seeded: Neo4jReader):
    un = {u["name"] for u in await seeded.unresolved(PUB, 20)}
    assert "Acme Roadmap" in un and "Secret Project" not in un and "Ventures" in un
    assert "Secret Project" in {u["name"] for u in await seeded.unresolved(LOCAL, 20)}
    rel = await seeded.relations(PUB, "b1")
    assert {r["target"] for r in rel["outgoing"]} >= {"Kareem", "Acme Roadmap"}
    nb = await seeded.neighbors(PUB, "b1", 1, [], "out", 50)
    assert "Secret Project" not in {x["title"] for x in nb["nodes"]}


async def test_lists_tags_types_recent_stats_are_scoped(seeded: Neo4jReader):
    assert {t["name"] for t in await seeded.tags(PUB, 50)} == {"client"}
    assert "health" in {t["name"] for t in await seeded.tags(LOCAL, 50)}
    assert {t["name"] for t in await seeded.types(PUB)} <= {"company", "person", "note"}
    rec = await seeded.recent(PUB, None, 20)
    assert [r["drive_id"] for r in rec][-1:] != ["p1"] and not {r["drive_id"] for r in rec} & {
        "p1",
        "x1",
        "s1",
    }
    assert rec[0]["superseded"] is False  # current notes before superseded ones
    ln = await seeded.list_notes(PUB, None, "client", "Business/MHB", None, 20)
    assert {r["drive_id"] for r in ln} == {"b1", "b3"}
    stats_pub = await seeded.stats(PUB)
    assert stats_pub["notes"] == 4 and "last_run" not in stats_pub
    stats_all = await seeded.stats(LOCAL)
    assert stats_all["notes"] == 7 and stats_all["last_run"]["changes"] == 7


async def test_index_age_and_ping(seeded: Neo4jReader):
    age = await seeded.index_age_s()
    assert age is not None and age > 0
    assert await seeded.ping() is True


async def test_cypher_read_runs_reads_and_neo4j_itself_refuses_writes(seeded: Neo4jReader):
    rows_, truncated = await seeded.cypher(
        "MATCH (n:Note) RETURN n.title AS t ORDER BY t LIMIT 3", {}
    )
    assert len(rows_) == 3 and truncated is False
    rows_, truncated = await seeded.cypher("MATCH (n:Note) RETURN n.title AS t", {})
    assert len(rows_) == 7
    with pytest.raises(ValueError):
        await seeded.cypher("CREATE (:Evil)", {})  # keyword guard
    # defence in depth: even if the guard were bypassed, the READ transaction is refused by Neo4j
    with pytest.raises(Exception, match="(?i)read|write"):
        await seeded._run(scope.admin("CREATE (:Evil)", {}))  # noqa: SLF001
    assert (await seeded.cypher("MATCH (e:Evil) RETURN count(e) AS c", {}))[0][0]["c"] == 0


async def test_the_corpus_stamp_moves_with_everything_the_corpus_is_built_from(
    seeded: Neo4jReader,
    g: Neo4jGraph,  # noqa: F811
):
    seen = [await seeded.corpus_stamp(PUB)]

    async def moved(what: str) -> None:
        now = await seeded.corpus_stamp(PUB)
        assert now != seen[-1], what
        seen.append(now)

    assert await seeded.corpus_stamp(PUB) == seen[-1]  # reading changes nothing
    await g.upsert_note(f("b9", "New.md", "Business/MHB/New.md"), n("New", "business/mhb"))
    await moved("a new note")
    await g.upsert_note(
        f("b9", "New.md", "Business/MHB/New.md"), n("New", "business/mhb", summary="edited")
    )
    await moved("an edit")
    await rows(
        g,
        "MATCH (a:Note {drive_id: 'b9'}), (b:Note {drive_id: 'b1'}) MERGE (a)-[:SUPERSEDED_BY]->(b)",
    )
    await moved("a successor edge with no note rewritten")
    await g.upsert_note(f("b9", "New.md", "Personal/New.md"), n("New", "personal"))
    await moved("a note moved out of sight")
    await g.delete_note("b1")
    await moved("a removed note")
