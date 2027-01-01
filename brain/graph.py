"""Neo4j implementation of GraphSink (docs/10 §4-5). Pointers only: no note body is ever stored.

Design points:
- Every call is idempotent and every write is ONE transaction (`execute_write`), so a crash never
  leaves a half-written note and a replayed batch converges to the same graph.
- Cypher text lives in brain/cypher.py; values are always parameters, and the only relationship
  types that reach query text come from RELATION_WHITELIST plus a few structural types.
- Link resolution is case-insensitive over title and aliases via `:NoteKey` lookup nodes (a
  unique-constrained index, so a link costs an index lookup instead of a scan). A link whose
  target has no note becomes a `:Stub`; a stub's incoming edges move onto the note when a note
  with that title/alias appears, and a deleted note's incoming edges become stubs again.
- The graph is derived: `clear_all()` + a re-crawl recreates everything.

Live-Neo4j behaviour is covered by tests/brain/test_graph_live.py (needs Docker or
NEO4J_TEST_URI); without it those tests skip and tests/brain/test_graph_cypher.py checks the
query-safety rules against a recording driver.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Awaitable, Callable
from typing import Any, LiteralString

from neo4j import AsyncDriver, AsyncGraphDatabase

from brain import cypher as q
from brain import v2
from brain.embed import embed_text, text_hash
from brain.model import RELATION_WHITELIST, DriveFile, ParsedNote
from brain.parser import normalize_name
from brain.ports import IndexerRun

Work = Callable[[Any], Awaitable[Any]]


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


KeyOf = Callable[[str], str]


def note_properties(
    file: DriveFile,
    note: ParsedNote,
    now: str,
    embeddings: bool = False,
    strict: bool = False,
    abstract: bool = False,
) -> dict[str, Any]:
    """Property map for the :Note node. `None` values remove a property (Neo4j SET semantics)."""
    props = {
        "title": note.title,
        "title_key": normalize_name(note.title),
        "slug": note.slug,
        "type": note.type,
        "aliases": list(note.aliases),
        "aliases_text": " ".join(note.aliases),
        "tags": list(note.tags),
        "tags_text": " ".join(note.tags),
        "summary": note.summary,
        "summary_source": note.summary_source,
        "status": note.status,
        "owner": note.owner,
        "created": note.created,
        "domain": note.domain,
        "path": file.path,
        "folder_id": file.folder_id,
        "mime_type": file.mime_type,
        "web_url": file.web_url,
        "modified_time": file.modified_time,
        "md5": file.md5,
        "size": file.size,
        "metadata_only": note.metadata_only,
        "parse_error": note.parse_error,
        "indexed_at": now,
    }
    if strict:  # indexer v2 fields; None removes a property
        props |= {
            "maturity": note.maturity,
            "volatility": note.volatility,
            "verified_at": note.verified_at,
            "review_after": note.review_after,
            # BRAIN-ABSTRACT: None (flag off, or no such field) removes the property
            "abstract": (note.abstract or None) if abstract else None,
            "topics": (list(note.topics) or None) if abstract else None,
        }
    if embeddings:  # hash of the ONLY text that is embedded; the vector is set later, by EmbedStage
        props["embed_src"] = text_hash(
            embed_text(
                note.title,
                note.aliases,
                note.tags,
                note.summary,
                note.summary_source,
                note.abstract if strict and abstract else "",
                note.topics if strict and abstract else (),
            )
        )
    return props


def name_keys(note: ParsedNote, key_of: KeyOf = normalize_name) -> list[str]:
    """The lookup keys this note answers to: its title and aliases, normalised."""
    seen: dict[str, None] = {}
    for name in (note.title, *note.aliases):
        key = key_of(name)
        if key:
            seen.setdefault(key, None)
    return list(seen)


def _target_names(note: ParsedNote, key_of: KeyOf = normalize_name) -> dict[str, str]:
    """key -> display name for every wikilink / relation target mentioned by the note."""
    names: dict[str, str] = {}
    for link in note.links:
        names.setdefault(key_of(link.target), link.target)
    for targets in note.relations.values():
        for t in targets:
            names.setdefault(key_of(t), t)
    for g in note.generic_relations:
        names.setdefault(key_of(g.target), g.target)
    names.pop("", None)
    return names


class Neo4jGraph:
    """GraphSink over Neo4j. `driver` is a neo4j AsyncDriver (see `connect`)."""

    def __init__(
        self,
        driver: AsyncDriver,
        database: str | None = None,
        embeddings_enabled: bool = False,
        strict: bool = False,  # indexer v2 (TASK-218)
        abstract: bool = False,  # BRAIN_ABSTRACT
    ) -> None:
        self._strict, self._abstract = strict, abstract
        self._key: KeyOf = v2.alias_key if strict else normalize_name
        self._driver = driver
        self._database = database
        self._embeddings = embeddings_enabled

    @classmethod
    def connect(
        cls,
        uri: str,
        user: str,
        password: str,
        database: str | None = None,
        embeddings_enabled: bool = False,
        strict: bool = False,
        abstract: bool = False,
    ) -> Neo4jGraph:
        logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
        driver = AsyncGraphDatabase.driver(
            uri, auth=(user, password), notifications_min_severity="OFF"
        )
        return cls(driver, database, embeddings_enabled, strict, abstract)

    async def close(self) -> None:
        await self._driver.close()

    # --- plumbing ------------------------------------------------------------------------------
    async def _write(self, work: Work) -> Any:
        async with self._driver.session(database=self._database) as session:
            return await session.execute_write(work)

    async def _read(self, work: Work) -> Any:
        async with self._driver.session(database=self._database) as session:
            return await session.execute_read(work)

    # --- GraphSink -----------------------------------------------------------------------------
    async def ensure_schema(self) -> None:
        statements: list[LiteralString] = list(
            q.SCHEMA
        )  # the vector index needs the dims: see below
        async with self._driver.session(database=self._database) as session:
            for stmt in statements:  # schema commands can't share a write transaction
                await (await session.run(stmt)).consume()  # a failed constraint surfaces here

    async def upsert_folder(
        self, drive_id: str, name: str, path: str, parent_id: str | None
    ) -> None:
        async def work(tx: Any) -> None:
            await tx.run(q.MERGE_FOLDER, id=drive_id, name=name, path=path)
            await tx.run(q.DELETE_FOLDER_PARENT, id=drive_id)
            if parent_id:
                await tx.run(q.LINK_FOLDER_PARENT, id=drive_id, parent=parent_id)

        await self._write(work)

    async def delete_folder(self, drive_id: str) -> None:
        async def work(tx: Any) -> None:
            await tx.run(q.DELETE_FOLDER, id=drive_id)

        await self._write(work)

    async def upsert_note(self, file: DriveFile, note: ParsedNote) -> None:
        now = _now()
        key_of, strict = self._key, self._strict
        keys = name_keys(note, key_of)
        names = _target_names(note, key_of)
        props = note_properties(file, note, now, self._embeddings, self._strict, self._abstract)
        drive_id = file.drive_id

        async def work(tx: Any) -> None:
            old = await (await tx.run(q.OLD_STATE, id=drive_id)).single()
            old_keys: list[str] = list(old["keys"]) if old else []
            old_tags: list[str] = list(old["tags"]) if old else []
            if strict:
                await tx.run(q.DELETE_TOMBSTONE, id=drive_id)  # restored from the trash
            await tx.run(q.MERGE_NOTE, id=drive_id, props=props)
            await tx.run(q.DELETE_OUTGOING, id=drive_id)
            if file.folder_id:
                await tx.run(q.LINK_FOLDER, id=drive_id, folder_id=file.folder_id)
            await tx.run(q.LINK_DOMAIN, id=drive_id, domain=note.domain)
            if note.tags:
                await tx.run(q.LINK_TAGS, id=drive_id, tags=list(note.tags))
            if keys:
                await tx.run(q.LINK_KEYS, id=drive_id, keys=keys)
            dropped_tags = [t for t in old_tags if t not in note.tags]
            if dropped_tags:
                await tx.run(q.DELETE_ORPHAN_TAGS, tags=dropped_tags)
            dropped_keys = [k for k in old_keys if k not in keys]
            if dropped_keys:
                # Other notes' edges that resolved to this note under a name it no longer has
                # become stubs again; then the unused lookup keys go.
                for rel_type in q.NOTE_EDGE_TYPES:
                    await tx.run(
                        q.edges_to_stub(rel_type, stale_only=True), id=drive_id, keys=keys, now=now
                    )
                await tx.run(q.DELETE_ORPHAN_KEYS, keys=dropped_keys)

            # Which targets are notes (and which one), which are stubs? Ambiguity per key.
            resolved: dict[str, tuple[str, bool]] = {}
            if names:
                result = await tx.run(q.RESOLVE_KEYS, id=drive_id, keys=list(names))
                resolved = {r["key"]: (r["drive_id"], bool(r["ambiguous"])) async for r in result}

            def split(items: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
                notes = [
                    {**i, "target": resolved[i["key"]][0], "ambiguous": resolved[i["key"]][1]}
                    for i in items
                    if i["key"] in resolved
                ]
                stubs = [i for i in items if i["key"] not in resolved]
                return notes, stubs

            def item(target: str, **extra: Any) -> dict[str, Any]:
                key = key_of(target)
                return {"key": key, "name": names.get(key, target), **extra}

            links = [item(link.target, count=link.count) for link in note.links]
            to_notes, to_stubs = split(links)
            if to_notes:
                await tx.run(q.LINK_TO_NOTES, id=drive_id, items=to_notes)
            if to_stubs:
                await tx.run(
                    q.LINK_TO_STUBS, id=drive_id, items=to_stubs, now=now, domain=note.domain
                )

            for rel_type, targets in note.relations.items():
                if rel_type not in RELATION_WHITELIST:  # parser guarantees it; enforce anyway
                    raise ValueError(f"relationship type not allowed: {rel_type!r}")
                to_notes, to_stubs = split([item(t) for t in targets])
                if to_notes:
                    await tx.run(q.relation_to_notes(rel_type), id=drive_id, items=to_notes)
                if to_stubs:
                    await tx.run(
                        q.relation_to_stubs(rel_type),
                        id=drive_id,
                        items=to_stubs,
                        now=now,
                        domain=note.domain,
                    )

            generic = [item(g.target, kind=g.kind) for g in note.generic_relations]
            to_notes, to_stubs = split(generic)
            if to_notes:
                await tx.run(q.GENERIC_TO_NOTES, id=drive_id, items=to_notes)
            if to_stubs:
                await tx.run(
                    q.GENERIC_TO_STUBS, id=drive_id, items=to_stubs, now=now, domain=note.domain
                )

            warnings = sorted(f"ambiguous_link: {k}" for k, (_, amb) in resolved.items() if amb)
            await tx.run(q.SET_WARNINGS, id=drive_id, warnings=warnings or None)

            if keys:
                # This note now owns its names: adopt stubs waiting for them, and re-point edges
                # keyed by those names if another note holds them too (the best one wins).
                waiting = await (await tx.run(q.WAITING_STUBS, keys=keys)).single()
                if waiting and waiting["c"]:
                    for rel_type in q.NOTE_EDGE_TYPES:
                        await tx.run(q.move_stub_edges(rel_type, only_keys=True), keys=keys)
                    await tx.run(q.DELETE_STUBS_BY_KEYS, keys=keys)
                shared = await (await tx.run(q.SHARED_KEYS, id=drive_id, keys=keys)).single()
                if shared and shared["c"]:
                    for rel_type in q.NOTE_EDGE_TYPES:
                        await tx.run(q.reresolve_incoming(rel_type), keys=keys)
                        await tx.run(q.flag_ambiguity(rel_type), keys=keys)

        await self._write(work)

    async def tombstone_note(self, drive_id: str) -> None:
        """Remove the note exactly as delete_note does, then leave the 30-day marker."""
        await self.delete_note(drive_id)

        async def work(tx: Any) -> None:
            await tx.run(q.MERGE_TOMBSTONE, id=drive_id, now=_now())

        await self._write(work)

    async def forget_tombstone(self, drive_id: str) -> None:
        async def work(tx: Any) -> None:
            await tx.run(q.DELETE_TOMBSTONE, id=drive_id)

        await self._write(work)

    async def purge_tombstones(self, days: int) -> None:
        before = (
            (dt.datetime.now(dt.UTC) - dt.timedelta(days=days))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

        async def work(tx: Any) -> None:
            await tx.run(q.PURGE_TOMBSTONES, before=before)

        await self._write(work)

    async def touch_note(self, file: DriveFile) -> None:
        """The content is unchanged: only Drive's version marks move."""

        async def work(tx: Any) -> None:
            await tx.run(q.TOUCH_NOTE, id=file.drive_id, md5=file.md5, modified_time=file.modified_time, size=file.size, now=_now())  # fmt: skip

        await self._write(work)

    async def isolate_ambiguous(self) -> list[list[str]]:
        """Unlink every edge made through a name that several notes hold; returns each group of drive ids."""

        async def work(tx: Any) -> list[list[str]]:
            found = [dict(r) async for r in await tx.run(q.COLLIDING_KEYS)]
            if found:
                keys = [f["key"] for f in found]
                for rel_type in q.NOTE_EDGE_TYPES:
                    await tx.run(q.unlink_ambiguous(rel_type), keys=keys, now=_now())
            return [list(f["ids"]) for f in found]

        return await self._write(work)

    async def snapshot(self) -> tuple[dict[str, dict[str, Any]], set[tuple[str, str, str]]]:
        """(note properties by id, authored edges as (source, type, name key)): what `rebuild --diff` compares."""

        async def work(tx: Any) -> tuple[dict[str, dict[str, Any]], set[tuple[str, str, str]]]:
            notes = {r["id"]: dict(r["props"]) async for r in await tx.run(q.SNAPSHOT_NOTES)}
            edges = {(r["src"], r["type"], r["key"]) async for r in await tx.run(q.SNAPSHOT_EDGES)}
            return notes, edges

        return await self._read(work)

    async def detector_view(
        self,
    ) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str, str | None, str | None]]]:
        """Read only (TASK-226): every note's properties, and every authored edge to a note or a stub."""

        async def work(
            tx: Any,
        ) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str, str | None, str | None]]]:
            notes = {r["id"]: dict(r["props"]) async for r in await tx.run(q.SNAPSHOT_NOTES)}
            result = await tx.run(q.DETECTOR_EDGES, types=list(q.NOTE_EDGE_TYPES))
            return notes, [(r["src"], r["type"], r["dst"], r["stub"]) async for r in result]

        return await self._read(work)

    async def delete_note(self, drive_id: str) -> None:
        now = _now()

        async def work(tx: Any) -> None:
            old = await (await tx.run(q.OLD_STATE, id=drive_id)).single()
            keys: list[str] = list(old["keys"]) if old else []
            tags: list[str] = list(old["tags"]) if old else []
            for rel_type in q.NOTE_EDGE_TYPES:  # incoming edges survive as edges to stubs
                await tx.run(q.edges_to_stub(rel_type), id=drive_id, now=now)
            await tx.run(q.DELETE_NOTE, id=drive_id)
            if keys:
                await tx.run(q.DELETE_ORPHAN_KEYS, keys=keys)
            if tags:
                await tx.run(q.DELETE_ORPHAN_TAGS, tags=tags)

        await self._write(work)

    async def resolve_stubs(self) -> int:
        async def work(tx: Any) -> int:
            for rel_type in q.NOTE_EDGE_TYPES:
                await tx.run(q.move_stub_edges(rel_type, only_keys=False))
            result = await tx.run(q.DELETE_RESOLVED_STUBS)
            record = await result.single()
            return int(record["c"]) if record and record["c"] is not None else 0

        return int(await self._write(work))

    async def record_run(self, run: IndexerRun) -> None:
        props = {
            "kind": run.kind,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "changes": run.changes,
            "errors": run.errors,
            "warnings": list(run.warnings),
        }

        async def work(tx: Any) -> None:
            await tx.run(q.MERGE_RUN, id=run.id, props=props)

        await self._write(work)

    async def note_count(self) -> int:
        async def work(tx: Any) -> int:
            rec = await (await tx.run(q.NOTE_COUNT)).single()
            return int(rec["notes"])

        return await self._read(work)

    async def counts(self) -> dict[str, int]:
        """Notes, links (real relations only), embedded notes and suggested links: the restore drill's yardstick."""

        async def work(tx: Any) -> dict[str, int]:
            rec = await (await tx.run(q.COUNTS)).single()
            return {k: int(rec[k]) for k in ("notes", "links", "embedded", "suggested")}

        return await self._read(work)

    async def business_notes(self) -> list[dict[str, Any]]:
        """Read-only: what brain/company.py decides over."""

        async def work(tx: Any) -> list[dict[str, Any]]:
            return [dict(r) async for r in await tx.run(q.BUSINESS_NOTES)]

        return await self._read(work)

    async def clear_all(self) -> None:
        async with self._driver.session(database=self._database) as session:
            result = await session.run(
                q.CLEAR_ALL
            )  # auto-commit: IN TRANSACTIONS can't run inside one
            await result.consume()

    # --- embeddings (brain/embed.py: EmbedStore) -------------------------------------------------
    async def embedding_meta(self) -> dict[str, Any] | None:
        async def work(tx: Any) -> dict[str, Any] | None:
            rec = await (await tx.run(q.EMBED_META_GET)).single()
            return dict(rec) if rec else None

        return await self._read(work)

    async def ensure_vector_index(self, model: str, dims: int) -> None:
        """Create the vector index for `dims`; if the stored model/dims differ, drop the index and
        every stored vector first (they are not comparable), then record the new ones."""
        meta = await self.embedding_meta()
        async with self._driver.session(database=self._database) as session:
            if not meta or meta.get("model") != model or int(meta.get("dims") or 0) != dims:
                await (await session.run(q.DROP_VECTOR_INDEX)).consume()
                await (await session.run(q.CLEAR_EMBEDDINGS)).consume()
            await (await session.run(q.vector_index(dims))).consume()
            await (await session.run(q.EMBED_META_SET, model=model, dims=int(dims))).consume()

    async def pending_embeddings(self, limit: int) -> list[dict[str, Any]]:
        async def work(tx: Any) -> list[dict[str, Any]]:
            return [dict(r) async for r in await tx.run(q.PENDING_EMBEDDINGS, limit=int(limit))]

        return await self._read(work)

    async def set_embedding(self, drive_id: str, embed_src: str, vector: list[float]) -> bool:
        """Store the vector only if the note still has the text hash it was computed for."""

        async def work(tx: Any) -> bool:
            rec = await (
                await tx.run(q.SET_EMBEDDING, id=drive_id, src=embed_src, vec=vector)
            ).single()
            return bool(rec and rec["c"])

        return bool(await self._write(work))

    async def suggest_links(self, threshold: float, top_k: int, max_pairs: int = 2000) -> int:
        """Recompute SUGGESTED_LINK edges (score >= threshold, best `top_k` neighbours per note)."""

        async def clear(tx: Any) -> None:
            await tx.run(q.SUGGEST_CLEAR)

        async def work(tx: Any) -> int:
            rec = await (
                await tx.run(
                    q.SUGGEST_PAIRS, kk=int(top_k) + 1 + 20, top_k=int(top_k), threshold=float(threshold),
                    max_pairs=int(max_pairs), now=_now(),
                )
            ).single()  # fmt: skip
            return int(rec["c"]) if rec else 0

        await self._write(clear)
        return int(await self._write(work))

    async def list_suggestions(self, limit: int = 100) -> list[dict[str, Any]]:
        async def work(tx: Any) -> list[dict[str, Any]]:
            return [dict(r) async for r in await tx.run(q.SUGGEST_LIST, limit=int(limit))]

        return await self._read(work)
