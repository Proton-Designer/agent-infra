"""Read side of the graph for brain-mcp. Nothing here writes, and nothing runs here that brain/mcp/scope.py did not build:
every note a query can return or traverse is marked SEE(var) and gets the caller's domain filter at that one door.

Queries are fixed text plus parameters. The only things formatted into query text are: relationship types taken from
brain.cypher.rel() (whitelist), one clamped integer path length, and fixed fragments of this package."""

from __future__ import annotations

import logging
import re
from typing import Any, Protocol

from neo4j import AsyncDriver, unit_of_work

from brain import cypher as c
from brain.embed import QUERY_TIMEOUT_S, Embedder, EmbedError, ModelMismatch
from brain.mcp import scope
from brain.mcp.access import Access
from brain.parser import normalize_name

log = logging.getLogger("brain.mcp.reader")
RRF_K = 60  # reciprocal rank fusion constant (docs/10 §7)
TEXT_POOL = 100  # candidates taken from each ranker AFTER the scope filters
VECTOR_CANDIDATES = 500  # nearest neighbours asked of the vector index before filtering
VECTOR_WIDEN = 2000  # asked once more when a narrow scope left fewer than k of the first 500
MAX_LIMIT = 100
DEFAULT_LIMIT = 20
CYPHER_ROWS = 500
CYPHER_TIMEOUT_S = 5
NOTE_TYPES = tuple(c.NOTE_EDGE_TYPES)  # relationship types a caller may traverse
_FORBIDDEN = re.compile(
    r"\b(create|merge|delete|detach|set|remove|drop|load\s+csv|foreach|in\s+transactions)\b"
    r"|\bcall\s*\{|\bapoc\.|\bdbms\.|\bdb\.(?!index\.fulltext|labels|relationshiptypes|propertykeys)",
    re.IGNORECASE,
)
_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def pointer_cols(alias: str = "n") -> str:
    """The pointer columns for a :Note alias, plus `superseded` (status superseded, or an
    outgoing SUPERSEDED_BY edge) and `stale` (needs verification, or a non-stable note past its review_after day). Alias is a fixed identifier chosen here, never user input."""
    return (
        f"{alias}.drive_id AS drive_id, {alias}.title AS title, {alias}.type AS type, "
        f"{alias}.summary AS summary, {alias}.tags AS tags, {alias}.path AS path, "
        f"{alias}.web_url AS web_url, {alias}.modified_time AS modified_time, "
        f"{alias}.domain AS domain, {alias}.status AS status, "
        f"(coalesce({alias}.status = 'superseded', false) "
        f"OR EXISTS {{ ({alias})-[:{c.rel('SUPERSEDED_BY')}]->() }}) "
        "AS superseded, "
        f"(coalesce({alias}.status = 'needs-verification', false) OR coalesce({alias}.review_after < toString(date()) "
        f"AND coalesce({alias}.volatility, '') <> 'stable', false)) AS stale"
    )


POINTER = pointer_cols("n")
# the graph view's node columns: pointer fields only (NO summary, NO text); the row shaping is an allow-list as well
GRAPH_NODE_COLS = (
    "n.drive_id AS id, n.title AS title, n.type AS type, n.domain AS domain, n.tags AS tags, "
    "n.modified_time AS modified, n.web_url AS url, n.status AS status, n.path AS path"
)


def clamp(limit: int | None, default: int = DEFAULT_LIMIT) -> int:
    return max(1, min(int(limit if limit is not None else default), MAX_LIMIT))


def lucene_escape(text: str) -> str:
    """User text as plain Lucene terms: operators and field syntax are neutralised."""
    return " ".join(_LUCENE_SPECIAL.sub(r"\\\1", text).split())


def ensure_read_only(query: str) -> None:
    """Defence in depth for admin cypher_read (the read transaction is the real guarantee)."""
    if ";" in query.strip().rstrip(";"):
        raise ValueError("one statement only")
    m = _FORBIDDEN.search(query)
    if m:
        raise ValueError(f"not a read-only query: {m.group(0)!r}")


def rrf(rankings: list[list[dict[str, Any]]], k: int) -> list[dict[str, Any]]:
    """Reciprocal rank fusion over already-FILTERED rankings (each list is ordered best first and
    contains only notes the caller may see, so an invisible note can neither appear nor shift a rank).
    score = sum 1/(RRF_K + rank). Superseded notes go last; ties break on drive_id (deterministic)."""
    fused: dict[str, dict[str, Any]] = {}
    for name, ranking in zip(("text", "vector"), rankings, strict=False):
        for rank, row in enumerate(ranking, start=1):
            hit = fused.setdefault(row["drive_id"], {**row, "score": 0.0, "matched_by": []})
            hit["score"] += 1.0 / (RRF_K + rank)
            hit["matched_by"].append(name)
    ordered = sorted(
        fused.values(), key=lambda h: (bool(h["superseded"]), -h["score"], h["drive_id"])
    )
    return ordered[:k]


class BrainReader(Protocol):
    @property
    def vector_enabled(self) -> bool: ...

    async def search(
        self,
        a: Access,
        query: str,
        k: int,
        type_: str | None,
        tags: list[str],
        mode: str = "hybrid",
    ) -> list[dict[str, Any]]: ...
    async def corpus(self, a: Access) -> list[dict[str, Any]]: ...
    async def vector_candidates(
        self, a: Access, query: str, type_: str | None, tags: list[str], limit: int
    ) -> list[str]: ...
    async def pointer(self, a: Access, drive_id: str) -> dict[str, Any] | None: ...
    async def find(
        self, a: Access, drive_id: str | None, title: str | None
    ) -> dict[str, Any] | None: ...
    async def relations(self, a: Access, drive_id: str) -> dict[str, Any]: ...
    async def neighbors(
        self, a: Access, drive_id: str, depth: int, rel_types: list[str], direction: str, limit: int
    ) -> dict[str, Any]: ...
    async def backlinks(self, a: Access, drive_id: str, limit: int) -> list[dict[str, Any]]: ...
    async def path(
        self, a: Access, src: str, dst: str, max_depth: int
    ) -> dict[str, Any] | None: ...
    async def list_notes(
        self, a: Access, type_: str | None, tag: str | None, folder: str | None,
        since: str | None, limit: int,
    ) -> list[dict[str, Any]]: ...  # fmt: skip
    async def tags(self, a: Access, limit: int) -> list[dict[str, Any]]: ...
    async def index_rows(
        self, a: Access, domain: str | None, limit: int
    ) -> list[dict[str, Any]]: ...
    async def business_notes(self, a: Access) -> list[dict[str, Any]]: ...
    async def types(self, a: Access) -> list[dict[str, Any]]: ...
    async def recent(self, a: Access, since: str | None, limit: int) -> list[dict[str, Any]]: ...
    async def unresolved(self, a: Access, limit: int) -> list[dict[str, Any]]: ...
    async def stats(self, a: Access) -> dict[str, Any]: ...
    async def graph_nodes(self, a: Access, limit: int) -> tuple[list[dict[str, Any]], bool]: ...
    async def graph_edges(self, a: Access, limit: int) -> tuple[list[dict[str, Any]], bool]: ...
    async def graph_stub_edges(
        self, a: Access, limit: int
    ) -> tuple[list[dict[str, Any]], bool]: ...
    async def graph_totals(self, a: Access) -> dict[str, Any]: ...
    async def graph_changed(
        self, a: Access, since: str, limit: int
    ) -> tuple[list[dict[str, Any]], bool]: ...
    async def cypher(
        self, query: str, params: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], bool]: ...
    async def index_age_s(self) -> float | None: ...
    async def ping(self) -> bool: ...


class Neo4jReader:
    def __init__(
        self,
        driver: AsyncDriver,
        database: str | None = None,
        embedder: Embedder | None = None,
        abstract_text: bool = False,
    ) -> None:
        self.abstract_text = (
            abstract_text  # BRAIN_ABSTRACT_TEXT: the corpus carries abstract/topics for BM25
        )
        self._driver, self._database = driver, database
        self._embedder = embedder  # None = text search only (BRAIN_EMBEDDINGS=off)
        self._mismatch_logged = False

    @property
    def vector_enabled(self) -> bool:
        return self._embedder is not None

    async def _run(
        self,
        query: scope.Query,
        *,
        tx_timeout_s: float = 30,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """One READ transaction (the server refuses writes in it), with a timeout. Returns
        (rows, truncated)."""
        if not isinstance(query, scope.Query):
            raise scope.UnscopedRead("only brain.mcp.scope builds what the reader runs")
        text, params = query.text, query.params

        @unit_of_work(timeout=tx_timeout_s)
        async def work(tx: Any) -> tuple[list[dict[str, Any]], bool]:
            result = await tx.run(text, **params)
            rows: list[dict[str, Any]] = []
            async for rec in result:
                rows.append(rec.data())
                if limit is not None and len(rows) > limit:
                    await result.consume()
                    return rows[:limit], True
            return rows, False

        async with self._driver.session(database=self._database) as session:
            return await session.execute_read(work)

    async def _rows(self, query: scope.Query) -> list[dict[str, Any]]:
        return (await self._run(query))[0]

    # --- notes ---------------------------------------------------------------------------------
    async def _text(self, a, query, type_, tags, limit, superseded_last):
        order = "superseded ASC, score DESC" if superseded_last else "score DESC"
        cypher = (
            "CALL db.index.fulltext.queryNodes('note_text', $q, {limit: 1000}) YIELD node AS n, score "
            "WHERE SEE(n) AND ($type IS NULL OR n.type = $type) "
            "AND all(t IN $tags WHERE t IN n.tags) "
            f"RETURN {POINTER}, score ORDER BY {order} LIMIT $k"
        )
        params = {"q": lucene_escape(query), "type": type_, "tags": tags, "k": limit}
        return await self._rows(scope.scoped(a, cypher, params))

    async def _vector(self, a, query, type_, tags, limit):
        """Nearest notes by embedding. The scope/type/tag filters run in the query on every candidate
        BEFORE ranking, so only visible notes are ever returned; raises EmbedError / a Neo4j error
        when Ollama or the index is unavailable (the caller decides what that means)."""
        assert self._embedder is not None
        import asyncio

        await self._check_model()  # before spending an Ollama call on an incomparable vector
        async with asyncio.timeout(QUERY_TIMEOUT_S):
            (vec,) = await self._embedder.embed([query])
        cypher = (
            c.VECTOR_SEARCH + "WHERE SEE(n) AND ($type IS NULL OR n.type = $type) "
            "AND all(t IN $tags WHERE t IN n.tags) "
            f"RETURN {POINTER}, score ORDER BY score DESC LIMIT $k"
        )
        params = {"vec": vec, "type": type_, "tags": tags, "k": limit}
        rows = await self._rows(scope.scoped(a, cypher, {**params, "kk": VECTOR_CANDIDATES}))
        if len(rows) < limit:  # a narrow scope can filter away most of the nearest 500: widen once
            rows = await self._rows(scope.scoped(a, cypher, {**params, "kk": VECTOR_WIDEN}))
        return rows

    async def _check_model(self) -> None:
        """The model recorded in :BrainMeta (written by the indexer) must be this reader's model."""
        assert self._embedder is not None
        rows = await self._rows(scope.meta("embed_meta"))
        recorded = rows[0].get("model") if rows else None
        if recorded != self._embedder.model:
            raise ModelMismatch(
                f"BRAIN_EMBED_MODEL is {self._embedder.model!r} but the index holds "
                f"{recorded!r} vectors"
                if recorded
                else "no embeddings are recorded in the index yet"
            )

    async def search(self, a, query, k, type_, tags, mode="hybrid"):
        k = clamp(k, 10)
        if mode == "text" or self._embedder is None:  # today's behaviour exactly
            return await self._text(a, query, type_, tags, k, True)
        try:
            vec_rows = await self._vector(a, query, type_, tags, TEXT_POOL)
        except ModelMismatch as e:  # config problem, not an outage: say so, once
            if mode == "vector":
                raise
            if not self._mismatch_logged:
                self._mismatch_logged = True
                log.error("hybrid search falls back to text: %s", e)
            return await self._text(a, query, type_, tags, k, True)
        except Exception as e:  # Ollama down/slow, index missing, ...
            if mode == "vector":
                raise EmbedError(f"vector search unavailable: {type(e).__name__}") from None
            log.warning("hybrid search fell back to text: %s", type(e).__name__)
            return await self._text(a, query, type_, tags, k, True)
        if mode == "vector":
            return rrf([[], vec_rows], k)
        text_rows = await self._text(a, query, type_, tags, TEXT_POOL, False)
        return rrf([text_rows, vec_rows], k)

    async def corpus(self, a):
        """Metadata of every note this caller may see (TASK-219 ranks it in process). A successor is listed only if visible too."""
        extra = ", n.abstract AS abstract, n.topics AS topics" if self.abstract_text else ""
        return await self._rows(scope.scoped(
            a,
            f"MATCH (n:Note) WHERE SEE(n) RETURN {POINTER}, n.aliases AS aliases, n.maturity AS maturity, "
            f"n.verification AS verification, [(n)-[:{c.rel('SUPERSEDED_BY')}]->(m:Note) WHERE SEE(m) | m.drive_id] "
            f"AS successors{extra}",
        ))  # fmt: skip

    async def corpus_stamp(self, a) -> tuple[Any, ...]:
        """What the corpus is built from, in four numbers (W2-4b): how many visible notes, the last time one was written, and
        how many SUPERSEDED_BY edges they have (all, and to a visible note): those can move without a note being rewritten."""
        rows = await self._rows(scope.scoped(
            a,
            "MATCH (n:Note) WHERE SEE(n) RETURN count(n) AS notes, max(n.indexed_at) AS at, "
            f"sum(size([(n)-[:{c.rel('SUPERSEDED_BY')}]->() | 1])) AS replaced, "
            f"sum(size([(n)-[:{c.rel('SUPERSEDED_BY')}]->(m:Note) WHERE SEE(m) | 1])) AS successors",
        ))  # fmt: skip
        r = rows[0] if rows else {}
        return (r.get("notes"), r.get("at"), r.get("replaced"), r.get("successors"))

    async def vector_candidates(self, a, query, type_, tags, limit):
        """Ids of the nearest visible notes; [] whenever embeddings are off or not usable (the search goes on without them)."""
        if self._embedder is None:
            return []
        try:
            return [r["drive_id"] for r in await self._vector(a, query, type_, tags, limit)]
        except Exception as e:
            log.warning("search goes on without vectors: %s", type(e).__name__)
            return []

    async def pointer(self, a, drive_id):
        rows = await self._rows(scope.scoped(
            a,
            f"MATCH (n:Note {{drive_id: $id}}) WHERE SEE(n) RETURN {POINTER}, n.md5 AS md5, "
            "n.folder_id AS folder_id, n.size AS size, n.mime_type AS mime_type, n.metadata_only AS metadata_only",
            {"id": drive_id},
        ))  # fmt: skip
        return rows[0] if rows else None

    async def find(self, a, drive_id, title):
        rows = await self._rows(scope.scoped(
            a,
            "MATCH (n:Note) WHERE ($id IS NOT NULL AND n.drive_id = $id) "
            "OR ($id IS NULL AND n.title_key = $tk) "
            f"WITH n WHERE SEE(n) RETURN {POINTER} ORDER BY superseded ASC, n.modified_time DESC LIMIT 1",
            {"id": drive_id, "tk": normalize_name(title or "")},
        ))  # fmt: skip
        return rows[0] if rows else None

    async def relations(self, a, drive_id):
        params = {"id": drive_id, "types": list(NOTE_TYPES)}
        out = await self._rows(scope.scoped(
            a,
            "MATCH (n:Note {drive_id: $id})-[r]->(m) WHERE SEE(n) AND type(r) IN $types "
            "AND ((m:Stub AND SEE(r)) OR (m:Note AND SEE(m))) "
            f"RETURN type(r) AS type, CASE WHEN m:Stub THEN {scope.stub_title('m')} ELSE m.title END AS target, "
            "labels(m)[0] AS kind, r.kind AS relation_kind ORDER BY type, target LIMIT 200",
            params,
        ))  # fmt: skip
        inc = await self._rows(scope.scoped(
            a,
            "MATCH (m:Note)-[r]->(n:Note {drive_id: $id}) WHERE SEE(n) AND SEE(m) "
            "AND type(r) IN $types RETURN count(r) AS c",
            params,
        ))  # fmt: skip
        return {"outgoing": out, "incoming_count": inc[0]["c"] if inc else 0}

    async def neighbors(self, a, drive_id, depth, rel_types, direction, limit):
        """Level-by-level so a path can only pass through notes the caller may see; stubs are
        returned as leaves and never expanded (their other referrers may be invisible)."""
        types = [t for t in rel_types if t in c.ALLOWED_REL_TYPES and t in NOTE_TYPES] or list(
            NOTE_TYPES
        )
        arrow = {"out": "-[r]->", "in": "<-[r]-", "both": "-[r]-"}[
            direction if direction in ("out", "in", "both") else "both"
        ]
        start = await self.pointer(a, drive_id)
        if start is None:
            return {"nodes": [], "edges": []}
        nodes: dict[str, dict[str, Any]] = {
            drive_id: {
                "id": drive_id, "title": start.get("title"), "kind": "Note", "type": start.get("type"),
                "summary": start.get("summary"), "domain": start.get("domain"),
                "superseded": start.get("superseded"),
            }
        }  # fmt: skip
        edges: list[dict[str, Any]] = []
        frontier = [drive_id]
        for _ in range(max(1, min(depth, 3))):
            rows = await self._rows(scope.scoped(
                a,
                "MATCH (a:Note) WHERE a.drive_id IN $frontier AND SEE(a) "
                f"MATCH (a){arrow}(b) WHERE type(r) IN $types AND ((b:Stub AND SEE(r)) OR (b:Note AND SEE(b))) "
                "RETURN a.drive_id AS a, type(r) AS type, startNode(r) = a AS outgoing, "
                "labels(b)[0] AS kind, coalesce(b.drive_id, b.name) AS bid, "
                f"CASE WHEN b:Stub THEN {scope.stub_title('b')} ELSE b.title END AS title, b.summary AS summary, "
                "b.type AS ntype, b.domain AS domain LIMIT $limit",
                {"frontier": frontier, "types": types, "limit": limit},
            ))  # fmt: skip
            nxt: list[str] = []
            for r in rows:
                key = r["bid"]
                if key not in nodes:
                    nodes[key] = {
                        "id": key, "title": r["title"], "kind": r["kind"], "type": r["ntype"],
                        "summary": r["summary"], "domain": r["domain"],
                    }  # fmt: skip
                    if r["kind"] == "Note":
                        nxt.append(key)
                src, dst = (r["a"], key) if r["outgoing"] else (key, r["a"])
                edges.append({"from": src, "to": dst, "type": r["type"]})
                if len(nodes) >= limit:
                    break
            frontier = nxt
            if not frontier or len(nodes) >= limit:
                break
        return {"nodes": list(nodes.values())[:limit], "edges": edges[: limit * 3]}

    async def backlinks(self, a, drive_id, limit):
        return await self._rows(scope.scoped(
            a,
            "MATCH (n:Note {drive_id: $id}) WHERE SEE(n) "
            "MATCH (m:Note)-[r]->(n) WHERE type(r) IN $types AND SEE(m) "
            f"RETURN {pointer_cols('m')}, type(r) AS relation "
            "ORDER BY superseded ASC, m.modified_time DESC LIMIT $limit",
            {"id": drive_id, "types": list(NOTE_TYPES), "limit": clamp(limit)},
        ))  # fmt: skip

    async def path(self, a, src, dst, max_depth):
        depth = max(1, min(int(max_depth), 6))  # literal in the pattern: clamped int only
        rows = await self._rows(scope.scoped(
            a,
            "MATCH (a:Note {drive_id: $src}), (b:Note {drive_id: $dst}) WHERE SEE(a) AND SEE(b) "
            f"MATCH pth = shortestPath((a)-[:{c.rel_union(c.NOTE_EDGE_TYPES)}*..{depth}]-(b)) "
            "WHERE all(x IN nodes(pth) WHERE x:Note AND SEE(x)) "
            "RETURN [x IN nodes(pth) | {drive_id: x.drive_id, title: x.title, domain: x.domain}] AS nodes, "
            "[r IN relationships(pth) | {from: startNode(r).drive_id, to: endNode(r).drive_id, "
            "type: type(r)}] AS edges LIMIT 1",
            {"src": src, "dst": dst},
        ))  # fmt: skip
        return rows[0] if rows else None

    async def list_notes(self, a, type_, tag, folder, since, limit):
        return await self._rows(scope.scoped(
            a,
            "MATCH (n:Note) WHERE SEE(n) AND ($type IS NULL OR n.type = $type) "
            "AND ($tag IS NULL OR $tag IN n.tags) "
            "AND ($folder IS NULL OR n.path STARTS WITH $folder) "
            "AND ($since IS NULL OR n.modified_time >= $since) "
            f"RETURN {POINTER} ORDER BY superseded ASC, n.modified_time DESC LIMIT $limit",
            {"type": type_, "tag": tag.casefold() if tag else None, "folder": folder,
             "since": since, "limit": clamp(limit)},
        ))  # fmt: skip

    async def index_rows(self, a, domain, limit):
        """Pointer metadata for the INDEX (TASK-220): the caller's domains first, then the optional domain; superseded left out."""
        return await self._rows(scope.scoped(
            a,
            "MATCH (n:Note) WHERE SEE(n) AND ($domain IS NULL OR n.domain = $domain OR n.domain STARTS WITH $domain + '/') "
            f"WITH n WHERE NOT (coalesce(n.status = 'superseded', false) OR EXISTS {{ (n)-[:{c.rel('SUPERSEDED_BY')}]->() }}) "
            "RETURN n.drive_id AS drive_id, n.title AS title, n.type AS type, n.summary AS summary, n.domain AS domain "
            "ORDER BY n.domain, n.type, n.title, n.drive_id LIMIT $limit",
            {"domain": domain, "limit": limit},
        ))  # fmt: skip

    async def tags(self, a, limit):
        return await self._rows(scope.scoped(
            a,
            "MATCH (n:Note) WHERE SEE(n) UNWIND n.tags AS tag "
            "RETURN tag AS name, count(*) AS count ORDER BY count DESC, name LIMIT $limit",
            {"limit": clamp(limit)},
        ))  # fmt: skip

    async def business_notes(self, a):
        """Item 30: what brain/company.py decides over, for the owner's page."""
        return await self._rows(scope.scoped(
            a,
            "MATCH (n:Note) WHERE SEE(n) AND (n.domain = 'business' OR n.domain STARTS WITH 'business/') "
            "RETURN n.drive_id AS drive_id, n.title AS title, n.domain AS domain, n.tags AS tags, n.summary AS summary, "
            "n.status AS status, n.path AS path",
        ))  # fmt: skip

    async def types(self, a):
        return await self._rows(scope.scoped(
            a,
            "MATCH (n:Note) WHERE SEE(n) RETURN n.type AS name, count(*) AS count "
            "ORDER BY count DESC, name LIMIT 100",
        ))  # fmt: skip

    async def recent(self, a, since, limit):
        return await self._rows(scope.scoped(
            a,
            "MATCH (n:Note) WHERE SEE(n) AND ($since IS NULL OR n.modified_time > $since) "
            f"RETURN {POINTER} ORDER BY superseded ASC, n.modified_time DESC LIMIT $limit",
            {"since": since, "limit": clamp(limit)},
        ))  # fmt: skip

    async def unresolved(self, a, limit):
        return await self._rows(scope.scoped(  # both the linking note AND the edge must be visible
            a,
            "MATCH (src:Note)-[r]->(s:Stub) WHERE SEE(src) AND SEE(r) AND type(r) IN $types "
            "WITH s, collect(DISTINCT {drive_id: src.drive_id, title: src.title})[..5] AS linked_from, "
            "count(DISTINCT src) AS referrers "
            f"RETURN {scope.stub_title('s')} AS name, referrers, linked_from "
            "ORDER BY referrers DESC, name LIMIT $limit",
            {"types": list(NOTE_TYPES), "limit": clamp(limit)},
        ))  # fmt: skip

    async def stats(self, a):
        notes = await self._rows(scope.scoped(
            a, "MATCH (n:Note) WHERE SEE(n) RETURN count(n) AS notes, count(DISTINCT n.domain) AS domains"
        ))  # fmt: skip
        out: dict[str, Any] = dict(notes[0]) if notes else {"notes": 0, "domains": 0}
        if a.all_domains:  # indexer health is global: only callers who see everything get it
            runs = await self._rows(scope.meta("last_run"))
            out["last_run"] = runs[0] if runs else None
            for label in ("Folder", "Tag", "Stub"):
                row = await self._rows(scope.meta(label.lower() + "s"))
                out[label.lower() + "s"] = row[0]["c"] if row else 0
        return out

    # ---- the live graph view (TASK-131): pointer columns only, every query domain-scoped, rows capped
    async def graph_nodes(self, a, limit):
        return await self._run(scope.scoped(
            a,
            f"MATCH (n:Note) WHERE SEE(n) RETURN {GRAPH_NODE_COLS} ORDER BY n.drive_id LIMIT $limit",
            {"limit": limit + 1},
        ), limit=limit)  # fmt: skip

    async def graph_edges(self, a, limit):
        return await self._run(scope.scoped(
            a,
            "MATCH (a:Note)-[r]->(b:Note) WHERE SEE(a) AND SEE(b) AND type(r) IN $types "
            "RETURN a.drive_id AS s, b.drive_id AS t, type(r) AS rel, r.kind AS kind "
            "ORDER BY s, t, rel LIMIT $limit",
            {"types": list(NOTE_TYPES), "limit": limit + 1},
        ), limit=limit)  # fmt: skip

    async def graph_stub_edges(self, a, limit):
        return await self._run(scope.scoped(  # a stub edge carries the LINKING note's domain: both must be visible
            a,
            "MATCH (a:Note)-[r]->(s:Stub) WHERE SEE(a) AND SEE(r) AND type(r) IN $types "
            f"RETURN a.drive_id AS s, s.name AS key, {scope.stub_title('s')} AS title, type(r) AS rel "
            "ORDER BY key, s LIMIT $limit",
            {"types": list(NOTE_TYPES), "limit": limit + 1},
        ), limit=limit)  # fmt: skip

    async def graph_totals(self, a):
        types = {"types": list(NOTE_TYPES)}
        notes = await self._rows(scope.scoped(
            a, "MATCH (n:Note) WHERE SEE(n) RETURN count(n) AS c, max(n.indexed_at) AS cursor"
        ))  # fmt: skip
        edges = await self._rows(scope.scoped(
            a, "MATCH (a:Note)-[r]->(b:Note) WHERE SEE(a) AND SEE(b) AND type(r) IN $types RETURN count(r) AS c", types
        ))  # fmt: skip
        stubs = await self._rows(scope.scoped(
            a,
            "MATCH (a:Note)-[r]->(s:Stub) WHERE SEE(a) AND SEE(r) AND type(r) IN $types RETURN count(DISTINCT s) AS c",
            types,
        ))  # fmt: skip
        return {
            "notes": notes[0]["c"] if notes else 0, "cursor": notes[0]["cursor"] if notes else None,
            "edges": edges[0]["c"] if edges else 0, "stubs": stubs[0]["c"] if stubs else 0,
        }  # fmt: skip

    async def graph_changed(self, a, since, limit):
        return await self._run(scope.scoped(
            a,
            f"MATCH (n:Note) WHERE SEE(n) AND n.indexed_at > $since RETURN {GRAPH_NODE_COLS}, "
            "n.indexed_at AS indexed_at ORDER BY n.indexed_at, n.drive_id LIMIT $limit",
            {"since": since, "limit": limit + 1},
        ), limit=limit)  # fmt: skip

    async def cypher(self, query, params):
        ensure_read_only(query)
        return await self._run(
            scope.admin(query, params), tx_timeout_s=CYPHER_TIMEOUT_S, limit=CYPHER_ROWS
        )

    async def index_age_s(self) -> float | None:
        """Seconds since the last successful indexer run (None if it never finished one)."""
        rows = await self._rows(scope.meta("index_age"))
        at = rows[0]["at"] if rows else None
        if not at:
            return None
        import datetime as dt

        try:
            then = dt.datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        except ValueError:
            return None
        return max(0.0, (dt.datetime.now(dt.UTC) - then).total_seconds())

    async def ping(self) -> bool:
        try:
            await self._rows(scope.meta("ping"))
            return True
        except Exception:
            return False
