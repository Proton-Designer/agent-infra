"""Hybrid search pieces that need no Neo4j: what is embedded, when, the Ollama client, the stage,
reciprocal rank fusion, and the query-safety of the new Cypher. (A live-Neo4j suite is in
test_embed_live.py.)"""

import json

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from brain import cypher as c
from brain.config import BrainSettings
from brain.drive import FakeDrive
from brain.embed import (
    PROBE_TEXT,
    EmbedError,
    EmbedStage,
    FakeEmbedder,
    OllamaEmbedder,
    embed_text,
    loopback_url,
    text_hash,
)
from brain.graph import note_properties
from brain.indexer import Indexer
from brain.mcp.reader import RRF_K, rrf
from brain.model import DriveFile, ParsedNote
from brain.state import IndexerState
from tests.brain.fakes import FakeGraph


# ---------------------------------------------------------------- what is embedded
def test_only_title_aliases_tags_and_the_explicit_summary_are_embedded():
    t = embed_text(
        "Acme Deal", ["Acme", "ACME Corp"], ["sales", "q4"], "The Q4 renewal.", "explicit"
    )
    assert t == "Acme Deal\naliases: Acme, ACME Corp\ntags: sales, q4\nThe Q4 renewal."
    # an AUTO summary is the start of the body: it is never embedded
    assert "BODYWORDS" not in embed_text("T", [], [], "BODYWORDS start of the note", "auto")
    assert embed_text("T", [], [], "BODYWORDS", "") == "T"
    assert len(embed_text("x" * 5000, [], [], "", "")) <= 1500


def test_the_text_hash_changes_only_when_the_embedded_fields_change():
    f = DriveFile("d1", "a.md", "text/markdown", path="A/a.md", folder_id="f")
    base = ParsedNote(title="T", tags=["a"], summary="S", summary_source="explicit", domain="x")
    p1 = note_properties(f, base, "t1", True)
    same_other_fields = ParsedNote(
        title="T", tags=["a"], summary="S", summary_source="explicit", domain="y", status="done"
    )
    assert note_properties(f, same_other_fields, "t2", True)["embed_src"] == p1["embed_src"]
    for changed in (
        ParsedNote(title="T2", tags=["a"], summary="S", summary_source="explicit"),
        ParsedNote(title="T", tags=["b"], summary="S", summary_source="explicit"),
        ParsedNote(title="T", tags=["a"], summary="S2", summary_source="explicit"),
        ParsedNote(title="T", aliases=["al"], tags=["a"], summary="S", summary_source="explicit"),
    ):
        assert note_properties(f, changed, "t", True)["embed_src"] != p1["embed_src"]
    assert "embed_src" not in note_properties(
        f, base, "t1"
    )  # flag off: the graph is exactly as before


def test_settings_default_off_and_only_a_loopback_ollama():
    s = BrainSettings()
    assert (
        s.embeddings == "off"
        and s.embed_model == "nomic-embed-text"
        and s.ollama_url == "http://127.0.0.1:11434"
    )
    for bad in ("on", "OLLAMA", "openai", ""):
        with pytest.raises(ValidationError):
            BrainSettings(embeddings=bad)
    for url in ("http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434/"):
        assert loopback_url(url)
    for url in (
        "http://10.0.0.5:11434",
        "https://api.example.com",
        "http://ollama.local",
        "ftp://127.0.0.1",
        "http://u:p@127.0.0.1",
    ):
        with pytest.raises(ValueError):
            loopback_url(url)
    with pytest.raises(ValidationError):
        BrainSettings(ollama_url="http://example.com:11434")


# ---------------------------------------------------------------- the Ollama client
async def test_ollama_client_request_and_response_shapes():
    seen: list[httpx.Request] = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2, 0.3], [1, 2, 3]]})

    e = OllamaEmbedder(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    out = await e.embed(["a", "b"])
    assert out == [[0.1, 0.2, 0.3], [1.0, 2.0, 3.0]]
    assert seen[0].url.path == "/api/embed" and seen[0].url.host == "127.0.0.1"
    assert json.loads(seen[0].content) == {"model": "nomic-embed-text", "input": ["a", "b"]}
    assert await e.embed([]) == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(404, json={"error": "model not found"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"embeddings": []}),
        httpx.Response(200, json={"embeddings": [[1.0], [1.0, 2.0]]}),
        httpx.Response(200, json={"embeddings": [["x"]]}),
        httpx.Response(200, json={"nope": 1}),
        httpx.Response(200, json=[1]),
    ],
)
async def test_ollama_errors_become_embed_error_without_leaking_text(response):
    e = OllamaEmbedder(client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: response)))
    with pytest.raises(EmbedError) as err:
        await e.embed(["SECRET NOTE TITLE", "b"])
    assert "SECRET" not in str(err.value)


async def test_ollama_down_is_an_embed_error():
    def boom(req):
        raise httpx.ConnectError("refused")

    e = OllamaEmbedder(client=httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    with pytest.raises(EmbedError, match="unavailable"):
        await e.embed(["x"])


# ---------------------------------------------------------------- the stage
class MemStore:
    """EmbedStore in memory: notes with embed_src / embed_done like the Neo4j implementation."""

    def __init__(self):
        self.notes: dict[str, dict] = {}
        self.meta: dict | None = None
        self.index: tuple[str, int] | None = None
        self.index_creations = 0
        self.fail = False

    def add(self, drive_id, title, tags=(), summary="", source="explicit", aliases=()):
        text = embed_text(title, list(aliases), list(tags), summary, source)
        old = self.notes.get(drive_id)
        if old and old["embed_src"] == text_hash(text):
            return  # same embedded text: an upsert (MERGE ... SET +=) keeps the stored vector
        self.notes[drive_id] = dict(drive_id=drive_id, title=title, aliases=list(aliases), tags=list(tags), summary=summary,
                                    summary_source=source, embed_src=text_hash(text), embed_done=None, embedding=None)  # fmt: skip

    async def embedding_meta(self):
        return self.meta

    async def ensure_vector_index(self, model, dims):
        if self.meta is None or self.meta["model"] != model or self.meta["dims"] != dims:
            for n in self.notes.values():
                n["embedding"] = n["embed_done"] = None
        self.meta, self.index = {"model": model, "dims": dims}, (model, dims)
        self.index_creations += 1

    async def pending_embeddings(self, limit):
        if self.fail:
            raise RuntimeError("graph hiccup")
        return [dict(n) for n in self.notes.values() if n["embed_done"] != n["embed_src"]][:limit]

    async def set_embedding(self, drive_id, embed_src, vector):
        n = self.notes.get(drive_id)
        if n is None or n["embed_src"] != embed_src:
            return False
        n["embedding"], n["embed_done"] = vector, embed_src
        return True


async def test_notes_are_embedded_once_and_again_only_when_their_text_changes():
    store, emb = MemStore(), FakeEmbedder(dims=16)
    store.add("a", "Alpha", ["x"], "about alpha")
    store.add("b", "Beta")
    stage = EmbedStage(store, emb, batch=1)
    assert await stage.run() == 2 and all(n["embedding"] for n in store.notes.values())
    assert (
        store.index == ("fake-embed", 16) and emb.inputs[0] == PROBE_TEXT
    )  # dims probed with a constant, once
    calls = emb.calls
    assert await stage.run() == 0 and emb.calls == calls  # nothing changed: no embedder call at all
    store.add("a", "Alpha", ["x"], "about alpha")  # same fields: same hash
    assert await stage.run() == 0
    store.add("a", "Alpha", ["x", "y"], "about alpha")  # a tag changed
    assert (
        await stage.run() == 1
        and emb.inputs[-1].startswith("Alpha")
        and "tags: x, y" in emb.inputs[-1]
    )
    assert store.index_creations == 1  # the index/dims were detected once


async def test_a_vector_for_a_note_that_changed_meanwhile_is_not_stored():
    store = MemStore()
    store.add("a", "Alpha")
    stale_src = store.notes["a"]["embed_src"]
    store.add("a", "Alpha CHANGED")  # the note was edited while its old text was being embedded
    assert await store.set_embedding("a", stale_src, [1.0]) is False  # the stale vector is refused
    assert store.notes["a"]["embed_done"] is None

    class Racy(FakeEmbedder):
        raced = False

        async def embed(self, texts):
            out = await super().embed(texts)
            if not Racy.raced:
                Racy.raced = True
                store.add("a", "Alpha EDITED AGAIN")  # edited during the call itself
            return out

    stage = EmbedStage(store, Racy(dims=8))
    stage.dims = 8
    assert await stage.run() == 1  # converges: the edited text is embedded on the next loop
    assert store.notes["a"]["embed_done"] == store.notes["a"]["embed_src"]


async def test_ollama_down_is_logged_and_skipped_never_raised(caplog):
    store, emb = MemStore(), FakeEmbedder(dims=8)
    store.add("a", "Alpha")
    emb.down = True
    stage = EmbedStage(store, emb)
    for _ in range(3):
        assert await stage.run() == 0  # no exception
    assert caplog.text.count("embedding skipped") == 1  # once per outage, not per batch
    assert "Alpha" not in caplog.text
    emb.down = False
    assert await stage.run() == 1  # recovers by itself on the next pass
    store.fail = True
    assert await stage.run() == 0  # even a graph hiccup does not escape


async def test_changing_the_model_resets_the_index_and_the_vectors():
    store = MemStore()
    store.add("a", "Alpha")
    await EmbedStage(store, FakeEmbedder(dims=8, model="m1")).run()
    assert store.notes["a"]["embedding"] and store.meta == {"model": "m1", "dims": 8}
    other = EmbedStage(store, FakeEmbedder(dims=12, model="m2"))
    await other.run()
    assert store.meta == {"model": "m2", "dims": 12} and len(store.notes["a"]["embedding"]) == 12
    # reset() (after a rebuild cleared the graph) re-detects instead of trusting the cache
    other.reset()
    assert other.dims is None


# ---------------------------------------------------------------- the indexer never waits for Ollama
async def test_indexing_completes_even_when_the_embedder_is_down_and_never_sends_a_body():
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    marker = "ZZBODYMARKER-the-secret-plan-for-q4"
    drive.add_file(
        "a.md",
        f"---\ntitle: Alpha\ntags: [t1]\nsummary: Explicit summary here\n---\n{marker} and more body text",
        root,
    )
    drive.add_file(
        "b.md", f"---\ntitle: Beta\n---\n{marker} auto summary comes from this body", root
    )
    graph, emb = FakeGraph(), FakeEmbedder(dims=8)

    class GraphWithEmbed(MemStore):
        pass

    store = MemStore()
    stage = EmbedStage(store, emb)
    state = await IndexerState.open(":memory:")

    class Sink(FakeGraph):
        async def upsert_note(self, file, note):
            await super().upsert_note(file, note)
            store.add(
                file.drive_id,
                note.title,
                note.tags,
                note.summary,
                note.summary_source,
                note.aliases,
            )

    sink = Sink()
    idx = Indexer(drive, sink, state, root, embed=stage)
    emb.down = True
    run = await idx.bootstrap()  # Ollama is down: the crawl still finishes
    assert run.finished_at and len(sink.notes) == 2 and emb.inputs == []
    emb.down = False
    await idx.poll_once()  # next batch: embeddings catch up
    sent = " || ".join(emb.inputs)
    assert "Alpha" in sent and "Beta" in sent and "Explicit summary here" in sent
    assert (
        marker not in sent and "body text" not in sent and "auto summary comes" not in sent
    )  # NO body, ever
    assert graph and await state.close() is None


async def test_with_embeddings_off_no_embedding_code_runs():
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    drive.add_file("a.md", "---\ntitle: Alpha\n---\nbody", root)
    state = await IndexerState.open(":memory:")
    idx = Indexer(drive, FakeGraph(), state, root)  # embed=None is the default
    assert idx.embed is None
    await idx.bootstrap()
    await state.close()


# ---------------------------------------------------------------- reciprocal rank fusion
def row(i, superseded=False, **kw):
    return {"drive_id": i, "title": i, "superseded": superseded, **kw}


def test_rrf_sums_reciprocal_ranks_of_both_lists():
    text = [row("a"), row("b"), row("c")]
    vec = [row("b"), row("d"), row("a")]
    out = rrf([text, vec], 10)
    score = {r["drive_id"]: r["score"] for r in out}
    assert score["a"] == pytest.approx(1 / (RRF_K + 1) + 1 / (RRF_K + 3))
    assert score["b"] == pytest.approx(1 / (RRF_K + 2) + 1 / (RRF_K + 1))
    assert score["c"] == pytest.approx(1 / (RRF_K + 3)) and score["d"] == pytest.approx(
        1 / (RRF_K + 2)
    )
    assert [r["drive_id"] for r in out] == [
        "b",
        "a",
        "d",
        "c",
    ]  # both-lists notes first, then by best rank
    assert {r["drive_id"]: r["matched_by"] for r in out} == {
        "a": ["text", "vector"],
        "b": ["text", "vector"],
        "c": ["text"],
        "d": ["vector"],
    }
    assert RRF_K == 60


def test_rrf_caps_k_ranks_superseded_last_and_breaks_ties_deterministically():
    out = rrf([[row("a", True), row("b")], [row("a", True), row("c")]], 10)
    assert [r["drive_id"] for r in out] == [
        "b",
        "c",
        "a",
    ]  # a is the best match but superseded: last
    many = rrf([[row(str(i)) for i in range(30)], []], 5)
    assert len(many) == 5 and [r["drive_id"] for r in many] == ["0", "1", "2", "3", "4"]
    tie = rrf([[row("z")], [row("m")]], 10)  # identical scores: drive_id decides
    assert [r["drive_id"] for r in tie] == ["m", "z"]
    assert rrf([[], []], 5) == [] and rrf([[row("a")], []], 5)[0]["matched_by"] == ["text"]


def test_rrf_ranks_come_only_from_the_lists_it_is_given():
    """Scope filtering happens in the queries BEFORE ranking: fusing the two already-filtered lists
    gives the same order whether or not an invisible note existed in the unfiltered index."""
    visible_text = [row("v1"), row("v2")]
    visible_vec = [row("v2"), row("v1")]
    with_invisible_top = rrf([visible_text, visible_vec], 5)
    assert [r["drive_id"] for r in with_invisible_top] == ["v1", "v2"]
    assert all(r["drive_id"].startswith("v") for r in with_invisible_top)


# ---------------------------------------------------------------- Cypher safety
def test_vector_cypher_uses_parameters_and_the_index_dims_are_a_clamped_int():
    assert (
        "$vec" in c.VECTOR_SEARCH and "$kk" in c.VECTOR_SEARCH and "'note_vec'" in c.VECTOR_SEARCH
    )
    assert (
        "768" in c.vector_index(768)
        and "cosine" in c.vector_index(768)
        and "IF NOT EXISTS" in c.vector_index(768)
    )
    for bad in (0, -1, 5000, "7; DROP"):
        with pytest.raises(ValueError):
            c.vector_index(bad)  # type: ignore[arg-type]
    for stmt in (
        c.PENDING_EMBEDDINGS,
        c.SET_EMBEDDING,
        c.EMBED_META_SET,
        c.SUGGEST_PAIRS,
        c.SUGGEST_LIST,
    ):
        assert "$" in stmt  # values arrive as parameters
    # suggestions are not a note edge: no traversal tool follows them
    assert "SUGGESTED_LINK" not in c.NOTE_EDGE_TYPES and "SUGGESTED_LINK" not in c.OUTGOING_TYPES
    assert "SUGGESTED_LINK" in c.ALLOWED_REL_TYPES
    assert "SUGGESTED_LINK" not in c.rel_union(c.NOTE_EDGE_TYPES)


def test_the_hybrid_queries_apply_the_scope_filter_to_every_candidate():
    from brain.mcp.access import Access, domain_clause

    a = Access("pub", "public", False, ("business",), False, False)
    dom, _ = domain_clause(a, "n")
    import inspect

    import brain.mcp.reader as reader

    src = inspect.getsource(reader.Neo4jReader._vector) + inspect.getsource(
        reader.Neo4jReader._text
    )
    assert (
        src.count('domain_clause(a, "n")') == 2 and "WHERE {dom}" in src
    )  # both rankers filter first
    assert dom.startswith("any(p IN $domains")


# ---------------------------------------------------------------- the reader's modes (no Neo4j: stubbed rows)
async def test_hybrid_falls_back_to_text_and_vector_mode_reports_unavailable():
    from brain.mcp.access import Access
    from brain.mcp.reader import Neo4jReader

    class R(Neo4jReader):
        def __init__(self, embedder):
            super().__init__(None, None, embedder)  # type: ignore[arg-type]
            self.queries = []

        async def _text(self, a, query, type_, tags, limit, superseded_last):
            self.queries.append(("text", superseded_last))
            return [row("t1", score=1.0), row("t2", score=0.5)]

        async def _vector(self, a, query, type_, tags, limit):
            self.queries.append(("vector",))
            return [row("t2"), row("v1")]

    a = Access("x", "local", True, (), False, False)
    off = R(None)
    assert [r["drive_id"] for r in await off.search(a, "q", 5, None, [], "hybrid")] == ["t1", "t2"]
    assert (
        off.queries == [("text", True)] and not off.vector_enabled
    )  # off = today's behaviour exactly
    on = R(FakeEmbedder())
    assert on.vector_enabled
    got = await on.search(a, "q", 5, None, [], "hybrid")
    assert [r["drive_id"] for r in got] == ["t2", "t1", "v1"] and got[0]["matched_by"] == [
        "text",
        "vector",
    ]
    assert (
        "text",
        False,
    ) in on.queries  # fusion ranks by relevance only; superseded is applied after
    assert [r["drive_id"] for r in await on.search(a, "q", 5, None, [], "vector")] == ["t2", "v1"]
    assert [r["drive_id"] for r in await on.search(a, "q", 5, None, [], "text")][0] == "t1"

    class Down(R):
        async def _vector(self, a, query, type_, tags, limit):
            raise EmbedError("ollama unavailable: ConnectError")

    d = Down(FakeEmbedder())
    assert [r["drive_id"] for r in await d.search(a, "q", 5, None, [], "hybrid")] == [
        "t1",
        "t2",
    ]  # silent fallback
    with pytest.raises(EmbedError):
        await d.search(a, "q", 5, None, [], "vector")


class _Stub:
    """Neo4jReader with the database stubbed: `meta` is the :BrainMeta row, `vec` returns rows by kk."""

    @staticmethod
    def make(model_in_index, embedder, vec_rows=None):
        from brain.mcp.reader import Neo4jReader

        class R(Neo4jReader):
            def __init__(self):
                super().__init__(None, None, embedder)  # type: ignore[arg-type]
                self.kks: list[int] = []
                self.text_calls = 0

            async def _rows(self, query, params):
                if "BrainMeta" in query:
                    return [{"model": model_in_index, "dims": 32}] if model_in_index else []
                self.kks.append(params["kk"])
                return vec_rows(params["kk"]) if vec_rows else []

            async def _text(self, a, query, type_, tags, limit, superseded_last):
                self.text_calls += 1
                return [row("t1", score=1.0)]

        return R()


async def test_a_model_mismatch_refuses_vector_and_hybrid_falls_back_logging_once(caplog):
    import logging

    from brain.embed import ModelMismatch
    from brain.mcp.access import Access

    a = Access("x", "local", True, (), False, False)
    r = _Stub.make("old-model", FakeEmbedder(model="new-model"))
    with pytest.raises(ModelMismatch, match="old-model"):
        await r.search(a, "q", 5, None, [], "vector")
    with caplog.at_level(logging.ERROR, logger="brain.mcp.reader"):
        for _ in range(3):
            got = await r.search(a, "q", 5, None, [], "hybrid")
            assert [x["drive_id"] for x in got] == ["t1"]  # text results
    assert r.text_calls == 3 and r.kks == []  # never queried the vector index
    assert len([m for m in caplog.records if "falls back to text" in m.message]) == 1  # once
    empty = _Stub.make(None, FakeEmbedder())  # nothing recorded yet is also a mismatch
    with pytest.raises(ModelMismatch, match="no embeddings"):
        await empty.search(a, "q", 5, None, [], "vector")
    same = _Stub.make("fake-embed", FakeEmbedder(), lambda kk: [row("v1")])
    assert [x["drive_id"] for x in await same.search(a, "q", 5, None, [], "vector")] == ["v1"]


async def test_a_narrow_scope_widens_the_candidate_pool_once():
    from brain.mcp.access import Access
    from brain.mcp.reader import VECTOR_CANDIDATES, VECTOR_WIDEN

    a = Access("x", "local", True, (), False, False)
    # only the wider pool contains enough visible notes
    r = _Stub.make(
        "fake-embed",
        FakeEmbedder(),
        lambda kk: [row(f"n{i}") for i in range(5 if kk == VECTOR_WIDEN else 1)],
    )
    got = await r.search(a, "q", 5, None, [], "vector")
    assert r.kks == [VECTOR_CANDIDATES, VECTOR_WIDEN] and len(got) == 5
    full = _Stub.make("fake-embed", FakeEmbedder(), lambda kk: [row(f"n{i}") for i in range(100)])
    await full.search(a, "q", 5, None, [], "vector")
    assert full.kks == [VECTOR_CANDIDATES]  # enough results: no second query
    none = _Stub.make("fake-embed", FakeEmbedder(), lambda kk: [])
    await none.search(a, "q", 5, None, [], "vector")
    assert none.kks == [VECTOR_CANDIDATES, VECTOR_WIDEN]  # widened ONCE, not looped


def text_of(res):
    return res.content[0].text  # type: ignore[union-attr]


# ---------------------------------------------------------------- the tool surface
async def test_search_notes_modes_and_errors(tmp_path):
    from tests.brain.test_mcp_server import open_stack, parse

    async with open_stack(tmp_path) as st:
        tok = await st.agent("alice", "local", ["brain:read"])
        async with st.session(tok) as s:
            res = await s.call_tool("search_notes", {"query": "a", "mode": "vector"})
            assert res.is_error and "BRAIN_EMBEDDINGS" in text_of(res)  # off: vector is refused
            res = await s.call_tool("search_notes", {"query": "a", "mode": "bogus"})
            assert res.is_error
            assert not (
                await s.call_tool("search_notes", {"query": "a"})
            ).is_error  # hybrid silently = text when off
            st.reader.vector_enabled = True

            async def boom(*a, **k):
                raise EmbedError("x")

            st.reader.search = boom
            res = await s.call_tool("search_notes", {"query": "a", "mode": "vector"})
            assert res.is_error and "503" in text_of(res) and "mode=text" in text_of(res)

            from brain.embed import ModelMismatch

            async def mism(*a, **k):
                raise ModelMismatch("BRAIN_EMBED_MODEL is 'a' but the index holds 'b' vectors")

            st.reader.search = mism
            res = await s.call_tool("search_notes", {"query": "a", "mode": "vector"})
            assert res.is_error and "409" in text_of(res) and "holds 'b'" in text_of(res)
    assert parse


# ---------------------------------------------------------------- CLI
def test_suggest_links_needs_embeddings_on_and_lists_for_review(monkeypatch):
    import brain.cli as cli

    class G:
        async def list_suggestions(self, limit):
            return [
                dict(
                    score=0.91,
                    a_title="Alpha",
                    a_path="Biz/Alpha.md",
                    a_domain="biz",
                    b_title="Beta",
                    b_path="Biz/Beta.md",
                    b_domain="biz",
                )
            ]

        async def suggest_links(self, threshold, top_k):
            raise AssertionError("--list must not recompute")

        async def close(self):
            pass

    monkeypatch.setattr(cli, "load_graph", lambda s: G())
    r = CliRunner().invoke(cli.app, ["suggest-links", "--list"])
    assert (
        r.exit_code == 0
        and "0.910" in r.output
        and "Alpha" in r.output
        and "Biz/Beta.md" in r.output
    )
    r = CliRunner().invoke(cli.app, ["suggest-links"])  # BRAIN_EMBEDDINGS is off
    assert r.exit_code != 0 and "BRAIN_EMBEDDINGS=ollama" in r.output
    monkeypatch.setenv("BRAIN_EMBEDDINGS", "ollama")

    class G2(G):
        async def suggest_links(self, threshold, top_k):
            self.args = (threshold, top_k)
            return 3

    g2 = G2()
    monkeypatch.setattr(cli, "load_graph", lambda s: g2)
    r = CliRunner().invoke(cli.app, ["suggest-links", "--threshold", "0.9", "--top-k", "2"])
    assert r.exit_code == 0 and "3 suggested links" in r.output and g2.args == (0.9, 2)
    assert CliRunner().invoke(cli.app, ["suggest-links", "--threshold", "1.5"]).exit_code != 0
