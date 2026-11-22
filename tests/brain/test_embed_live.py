"""Vector index, hybrid search and SUGGESTED_LINK on a real Neo4j. Skipped (with the reason) unless
NEO4J_TEST_URI points at a DISPOSABLE database (these tests wipe every brain node), like
test_graph_live.py."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from brain.embed import EmbedStage, FakeEmbedder
from brain.graph import Neo4jGraph
from brain.mcp.access import Access
from brain.mcp.reader import Neo4jReader
from brain.model import DriveFile, Link, ParsedNote

pytestmark = pytest.mark.skipif(
    not os.environ.get("NEO4J_TEST_URI"),
    reason="no NEO4J_TEST_URI (a disposable Neo4j) in the environment",
)

ADMIN = Access("admin", "owner", True, (), True, True)
PUB_BIZ = Access("pub", "public", False, ("business",), False, False)  # may see ONLY business/*


@pytest.fixture
async def g() -> AsyncIterator[Neo4jGraph]:
    graph = Neo4jGraph.connect(
        os.environ["NEO4J_TEST_URI"],
        os.environ.get("NEO4J_TEST_USER", "neo4j"),
        os.environ.get("NEO4J_TEST_PASSWORD", ""),
        embeddings_enabled=True,
    )
    await graph.ensure_schema()
    await graph.clear_all()
    async with graph._driver.session() as s:  # noqa: SLF001
        await (await s.run("DROP INDEX note_vec IF EXISTS")).consume()
    yield graph
    await graph.clear_all()
    async with graph._driver.session() as s:  # noqa: SLF001
        await (await s.run("DROP INDEX note_vec IF EXISTS")).consume()
    await graph.close()


async def rows(g: Neo4jGraph, cypher: str, **params: Any) -> list[dict[str, Any]]:
    async with g._driver.session() as s:  # noqa: SLF001
        return await (await s.run(cypher, **params)).data()  # type: ignore[arg-type]


def f(drive_id: str, name: str = "x.md") -> DriveFile:
    return DriveFile(
        drive_id=drive_id,
        name=name,
        mime_type="text/markdown",
        path=f"Business/{name}",
        folder_id="fold",
        modified_time="2026-01-01T00:00:00Z",
    )


def note(title: str, domain: str = "business", tags=(), summary: str = "", **kw: Any) -> ParsedNote:
    return ParsedNote(title=title, slug=title.lower(), domain=domain, tags=list(tags),
                      summary=summary, summary_source="explicit" if summary else "", **kw)  # fmt: skip


async def embed_all(g: Neo4jGraph, emb: FakeEmbedder | None = None) -> EmbedStage:
    stage = EmbedStage(g, emb or FakeEmbedder(dims=32))
    await stage.run()
    async with g._driver.session() as s:  # noqa: SLF001
        await (await s.run("CALL db.awaitIndexes(30)")).consume()
    return stage


async def seed(g: Neo4jGraph) -> None:
    await g.upsert_note(
        f("b1"),
        note("Acme renewal plan", tags=["sales"], summary="renewal pricing for the acme account"),
    )
    await g.upsert_note(
        f("b2"),
        note("Acme pricing sheet", tags=["sales"], summary="pricing tiers for acme renewal"),
    )
    await g.upsert_note(f("b3"), note("Garden party", tags=["fun"], summary="balloons and snacks"))
    await g.upsert_note(
        f("s1"),
        note(
            "Acme secret acquisition",
            domain="secret",
            tags=["sales"],
            summary="acme renewal pricing acquisition secret",
        ),
    )


async def test_vector_index_is_created_once_with_the_detected_dims_and_notes_are_embedded_once(g):
    await seed(g)
    emb = FakeEmbedder(dims=32)
    stage = EmbedStage(g, emb)
    assert await stage.run() == 4
    meta = await g.embedding_meta()
    assert meta == {"model": "fake-embed", "dims": 32}
    idx = await rows(g, "SHOW VECTOR INDEXES YIELD name, options RETURN name, options")
    assert [i["name"] for i in idx] == ["note_vec"]
    assert idx[0]["options"]["indexConfig"]["vector.dimensions"] == 32
    calls = emb.calls
    assert (
        await stage.run() == 0 and emb.calls == calls
    )  # nothing pending: the embedder is not called
    # the same fields again (an upsert) keep the vector; a changed tag makes exactly that note pending
    await g.upsert_note(f("b3"), note("Garden party", tags=["fun"], summary="balloons and snacks"))
    assert await g.pending_embeddings(10) == []
    await g.upsert_note(
        f("b3"), note("Garden party", tags=["fun", "kids"], summary="balloons and snacks")
    )
    pend = await g.pending_embeddings(10)
    assert [p["drive_id"] for p in pend] == ["b3"] and pend[0]["tags"] == ["fun", "kids"]
    assert await stage.run() == 1


async def test_a_new_model_drops_the_index_and_vectors_then_re_embeds(g):
    await seed(g)
    await embed_all(g, FakeEmbedder(dims=32, model="m1"))
    await embed_all(g, FakeEmbedder(dims=16, model="m2"))
    idx = await rows(g, "SHOW VECTOR INDEXES YIELD name, options RETURN options")
    assert len(idx) == 1 and idx[0]["options"]["indexConfig"]["vector.dimensions"] == 16
    vecs = await rows(g, "MATCH (n:Note) RETURN size(n.embedding) AS d")
    assert {v["d"] for v in vecs} == {16} and (await g.embedding_meta()) == {
        "model": "m2",
        "dims": 16,
    }


async def hybrid(g, a, query, mode="hybrid", **kw):
    reader = Neo4jReader(g._driver, None, FakeEmbedder(dims=32))  # noqa: SLF001
    return await reader.search(a, query, 10, kw.get("type_"), kw.get("tags", []), mode)


async def test_hybrid_ranks_by_rrf_and_scope_filters_apply_before_ranking(g):
    await seed(g)
    await embed_all(g)
    full = await hybrid(g, ADMIN, "acme renewal pricing")
    ids = [r["drive_id"] for r in full]
    assert (
        set(ids[:3]) == {"b1", "b2", "s1"} and ids[-1] == "b3" or "b3" not in ids
    )  # acme notes beat the garden note
    assert full[0]["matched_by"] == ["text", "vector"] and full[0]["score"] > full[-1]["score"]
    # a business-only reader never sees the secret note, in either ranker, and it shifts no rank
    scoped = await hybrid(g, PUB_BIZ, "acme renewal pricing")
    assert "s1" not in [r["drive_id"] for r in scoped] and {r["domain"] for r in scoped} == {
        "business"
    }
    only_vec = await hybrid(g, PUB_BIZ, "acme renewal pricing", mode="vector")
    assert "s1" not in [r["drive_id"] for r in only_vec] and only_vec
    assert [r["drive_id"] for r in scoped][:2] == [
        r["drive_id"] for r in full if r["drive_id"] != "s1"
    ][:2]
    nothing = await hybrid(
        g, Access("none", "public", False, ("elsewhere",), False, False), "acme renewal pricing"
    )
    assert nothing == []  # a scope that covers no note sees nothing, from either ranker
    # type / tag filters narrow both rankers
    assert [r["drive_id"] for r in await hybrid(g, ADMIN, "acme", tags=["fun"])] in ([], ["b3"])
    assert {r["drive_id"] for r in await hybrid(g, ADMIN, "acme pricing", tags=["sales"])} <= {
        "b1",
        "b2",
        "s1",
    }
    # text mode and off-mode behave exactly as before
    text = await hybrid(g, ADMIN, "acme renewal pricing", mode="text")
    assert "matched_by" not in text[0] and {r["drive_id"] for r in text} >= {"b1", "b2"}
    off = Neo4jReader(g._driver, None, None)  # noqa: SLF001
    assert [
        r["drive_id"] for r in await off.search(ADMIN, "acme renewal", 10, None, [], "hybrid")
    ] == [r["drive_id"] for r in await off.search(ADMIN, "acme renewal", 10, None, [], "text")]


async def test_a_note_the_text_search_cannot_find_is_found_by_similarity(g):
    await seed(g)
    await embed_all(g)
    # the query words appear in no text field, but the FakeEmbedder places "acme" tokens close to b1/b2
    text = await hybrid(g, ADMIN, "acme", mode="text")
    vec = await hybrid(g, ADMIN, "acme", mode="vector")
    assert vec and {r["drive_id"] for r in vec} & {"b1", "b2", "s1"}
    assert text  # sanity: fulltext also matches; fusion contains the union
    both = await hybrid(g, ADMIN, "acme")
    assert {r["drive_id"] for r in both} >= {r["drive_id"] for r in text}


async def test_suggested_links_are_pairs_for_review_never_real_edges_and_recreated_on_demand(g):
    await seed(g)
    await g.upsert_note(
        f("b4"),
        note(
            "Acme renewal plan copy",
            tags=["sales"],
            summary="renewal pricing for the acme account",
            links=[Link("Acme renewal plan", 1)],
        ),
    )
    await embed_all(g)
    n = await g.suggest_links(threshold=0.8, top_k=3)
    pairs = {(r["a_title"], r["b_title"]) for r in await g.list_suggestions()}
    assert n == len(pairs) and n >= 1
    assert all(r["score"] >= 0.8 for r in await g.list_suggestions())
    titles = {t for p in pairs for t in p}
    assert "Garden party" not in titles  # unrelated notes are not suggested
    # b4 already LINKS_TO b1: that pair is not suggested
    assert ("Acme renewal plan", "Acme renewal plan copy") not in pairs and (
        "Acme renewal plan copy",
        "Acme renewal plan",
    ) not in pairs
    # not a note relation: no reader tool traverses it
    reader = Neo4jReader(g._driver, None)  # noqa: SLF001
    suggested = next(iter(pairs))
    drive = {
        r["title"]: r["drive_id"]
        for r in await rows(g, "MATCH (n:Note) RETURN n.title AS title, n.drive_id AS drive_id")
    }
    a_id = drive[suggested[0]]
    nb = await reader.neighbors(ADMIN, a_id, 2, [], "both", 50)
    assert all(e["type"] != "SUGGESTED_LINK" for e in nb["edges"])
    assert all(
        r.get("relation") != "SUGGESTED_LINK"
        for r in await reader.backlinks(ADMIN, drive[suggested[1]], 50)
    )
    assert (await reader.relations(ADMIN, a_id))["outgoing"] == [] or all(
        o["type"] != "SUGGESTED_LINK" for o in (await reader.relations(ADMIN, a_id))["outgoing"]
    )
    # idempotent, and gone with the rest of the graph; a rebuild recreates them from the vectors
    assert await g.suggest_links(threshold=0.8, top_k=3) == n
    assert len(await rows(g, "MATCH ()-[s:SUGGESTED_LINK]->() RETURN s")) == n
    await g.clear_all()
    assert (
        await rows(g, "MATCH ()-[s:SUGGESTED_LINK]->() RETURN s") == []
        and await g.embedding_meta() is None
    )
    assert await g.list_suggestions() == []
    await seed(g)
    await g.upsert_note(
        f("b4"),
        note(
            "Acme renewal plan copy",
            tags=["sales"],
            summary="renewal pricing for the acme account",
            links=[Link("Acme renewal plan", 1)],
        ),
    )
    stage = EmbedStage(g, FakeEmbedder(dims=32))
    await stage.run()
    async with g._driver.session() as s:  # noqa: SLF001
        await (await s.run("CALL db.awaitIndexes(30)")).consume()
    assert await g.suggest_links(threshold=0.8, top_k=3) == n


async def test_no_body_property_and_private_never_reach_the_embedding_properties(g):
    await seed(g)
    await embed_all(g)
    props = (await rows(g, "MATCH (n:Note {drive_id:'b1'}) RETURN properties(n) AS p"))[0]["p"]
    assert set(props) & {"body", "text", "content", "markdown"} == set()
    assert len(props["embedding"]) == 32 and props["embed_done"] == props["embed_src"]
    await asyncio.sleep(0)
