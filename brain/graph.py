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
from collections.abc import Awaitable, Callable
from typing import Any, LiteralString

from neo4j import AsyncDriver, AsyncGraphDatabase

from brain import cypher as q
from brain.model import RELATION_WHITELIST, DriveFile, ParsedNote
from brain.parser import normalize_name
from brain.ports import IndexerRun

Work = Callable[[Any], Awaitable[Any]]


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def note_properties(file: DriveFile, note: ParsedNote, now: str) -> dict[str, Any]:
    """Property map for the :Note node. `None` values remove a property (Neo4j SET semantics)."""
    return {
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


def name_keys(note: ParsedNote) -> list[str]:
    """The lookup keys this note answers to: its title and aliases, normalised."""
    seen: dict[str, None] = {}
    for name in (note.title, *note.aliases):
        key = normalize_name(name)
        if key:
            seen.setdefault(key, None)
    return list(seen)


def _target_names(note: ParsedNote) -> dict[str, str]:
    """key -> display name for every wikilink / relation target mentioned by the note."""
    names: dict[str, str] = {}
    for link in note.links:
        names.setdefault(normalize_name(link.target), link.target)
    for targets in note.relations.values():
        for t in targets:
            names.setdefault(normalize_name(t), t)
    for g in note.generic_relations:
        names.setdefault(normalize_name(g.target), g.target)
    names.pop("", None)
    return names


class Neo4jGraph:
    """GraphSink over Neo4j. `driver` is a neo4j AsyncDriver (see `connect`)."""

    def __init__(
        self, driver: AsyncDriver, database: str | None = None, embeddings_enabled: bool = False
    ) -> None:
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
    ) -> Neo4jGraph:
        driver = AsyncGraphDatabase.driver(uri, auth=(user, password))
        return cls(driver, database, embeddings_enabled)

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
        statements: list[LiteralString] = list(q.SCHEMA)
        if self._embeddings:
            statements.append(q.VECTOR_INDEX)
        async with self._driver.session(database=self._database) as session:
            for stmt in statements:  # schema commands can't share a write transaction
                await session.run(stmt)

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
        keys = name_keys(note)
        names = _target_names(note)
        props = note_properties(file, note, now)
        drive_id = file.drive_id

        async def work(tx: Any) -> None:
            await tx.run(q.MERGE_NOTE, id=drive_id, props=props)
            await tx.run(q.DELETE_OUTGOING, id=drive_id)
            if file.folder_id:
                await tx.run(q.LINK_FOLDER, id=drive_id, folder_id=file.folder_id)
            await tx.run(q.LINK_DOMAIN, id=drive_id, domain=note.domain)
            if note.tags:
                await tx.run(q.LINK_TAGS, id=drive_id, tags=list(note.tags))
            if keys:
                await tx.run(q.LINK_KEYS, id=drive_id, keys=keys)

            # Which targets are notes (and which one), which are stubs?
            resolved: dict[str, str] = {}
            if names:
                result = await tx.run(q.RESOLVE_KEYS, id=drive_id, keys=list(names))
                resolved = {r["key"]: r["drive_id"] async for r in result}

            def split(items: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
                notes = [{**i, "target": resolved[i["key"]]} for i in items if i["key"] in resolved]
                stubs = [i for i in items if i["key"] not in resolved]
                return notes, stubs

            def item(target: str, **extra: Any) -> dict[str, Any]:
                key = normalize_name(target)
                return {"key": key, "name": names.get(key, target), **extra}

            links = [item(link.target, count=link.count) for link in note.links]
            to_notes, to_stubs = split(links)
            if to_notes:
                await tx.run(q.LINK_TO_NOTES, id=drive_id, items=to_notes)
            if to_stubs:
                await tx.run(q.LINK_TO_STUBS, id=drive_id, items=to_stubs, now=now)

            for rel_type, targets in note.relations.items():
                if rel_type not in RELATION_WHITELIST:  # parser guarantees it; enforce anyway
                    raise ValueError(f"relationship type not allowed: {rel_type!r}")
                to_notes, to_stubs = split([item(t) for t in targets])
                if to_notes:
                    await tx.run(q.relation_to_notes(rel_type), id=drive_id, items=to_notes)
                if to_stubs:
                    await tx.run(
                        q.relation_to_stubs(rel_type), id=drive_id, items=to_stubs, now=now
                    )

            generic = [item(g.target, kind=g.kind) for g in note.generic_relations]
            to_notes, to_stubs = split(generic)
            if to_notes:
                await tx.run(q.GENERIC_TO_NOTES, id=drive_id, items=to_notes)
            if to_stubs:
                await tx.run(q.GENERIC_TO_STUBS, id=drive_id, items=to_stubs, now=now)

            # This note now owns its title/alias names: adopt stubs that were waiting for them.
            if keys:
                for rel_type in q.NOTE_EDGE_TYPES:
                    await tx.run(
                        q.move_stub_edges(rel_type, only_keys=True), id=drive_id, keys=keys
                    )
                await tx.run(q.DELETE_STUBS_BY_KEYS, keys=keys)

        await self._write(work)

    async def delete_note(self, drive_id: str) -> None:
        now = _now()

        async def work(tx: Any) -> None:
            for rel_type in q.NOTE_EDGE_TYPES:  # incoming edges survive as edges to stubs
                await tx.run(q.edges_to_stub(rel_type), id=drive_id, now=now)
            await tx.run(q.DELETE_NOTE, id=drive_id)
            await tx.run(q.DELETE_ORPHAN_KEYS)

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

    async def clear_all(self) -> None:
        async with self._driver.session(database=self._database) as session:
            await session.run(q.CLEAR_ALL)  # auto-commit: IN TRANSACTIONS can't run inside one
