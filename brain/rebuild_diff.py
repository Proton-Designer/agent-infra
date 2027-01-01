"""`brain rebuild --diff` (TASK-218): rebuild the whole graph IN MEMORY from Drive and compare it with the live one.

Neo4j Community has one database, so nothing is written to it: the live side is read, the rebuild uses a throwaway indexer state.
The output names drive ids, property names and edge types only (never titles, summaries or link names)."""

from __future__ import annotations

from typing import Any

from brain import v2 as frontmatter
from brain.graph import note_properties
from brain.indexer import Indexer
from brain.model import DriveFile, ParsedNote
from brain.parser import normalize_name
from brain.ports import IndexerRun
from brain.state import IndexerState

# written by the indexer about itself, or computed after the fact: not facts about the file
IGNORED = frozenset({"indexed_at", "embedding", "embed_src", "embed_done", "link_warnings"})


class MemoryGraph:
    """A GraphSink that keeps note properties and authored edges as (source, type, name key)."""

    def __init__(self, strict: bool, abstract: bool = False) -> None:
        self.strict, self.abstract = strict, abstract
        self.notes: dict[str, dict[str, Any]] = {}
        self.edges: dict[str, set[tuple[str, str, str]]] = {}

    async def upsert_note(self, file: DriveFile, note: ParsedNote) -> None:
        key = frontmatter.alias_key if self.strict else normalize_name
        props = note_properties(file, note, "", strict=self.strict, abstract=self.abstract)
        self.notes[file.drive_id] = {k: v for k, v in props.items() if v is not None}
        named = [("LINKS_TO", link.target) for link in note.links]
        named += [(rel, target) for rel, targets in note.relations.items() for target in targets]
        named += [("RELATES", g.target) for g in note.generic_relations]
        self.edges[file.drive_id] = {
            (file.drive_id, kind, key(target)) for kind, target in named if key(target)
        }

    async def delete_note(self, drive_id: str) -> None:
        self.notes.pop(drive_id, None)
        self.edges.pop(drive_id, None)

    tombstone_note = delete_note

    async def touch_note(self, file: DriveFile) -> None:
        pass

    async def forget_tombstone(self, drive_id: str) -> None:
        pass

    async def purge_tombstones(self, days: int) -> None:
        pass

    async def isolate_ambiguous(self) -> list[list[str]]:
        return []  # edges keep their name keys here as they do live, whether linked to a note or a stub

    async def ensure_schema(self) -> None:
        pass

    async def upsert_folder(
        self, drive_id: str, name: str, path: str, parent_id: str | None
    ) -> None:
        pass

    async def delete_folder(self, drive_id: str) -> None:
        pass

    async def detector_view(
        self,
    ) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str, str | None, str | None]]]:
        return {}, []

    async def resolve_stubs(self) -> int:
        return 0

    async def record_run(self, run: IndexerRun) -> None:
        pass

    async def note_count(self) -> int:
        return len(self.notes)

    async def clear_all(self) -> None:
        self.notes.clear()
        self.edges.clear()


def diff(
    live: tuple[dict[str, dict[str, Any]], set[tuple[str, str, str]]], built: MemoryGraph
) -> list[str]:
    notes, edges = live
    lines = [f"missing from the live graph: {i}" for i in sorted(built.notes.keys() - notes.keys())]
    lines += [f"only in the live graph: {i}" for i in sorted(notes.keys() - built.notes.keys())]
    for drive_id in sorted(notes.keys() & built.notes.keys()):
        was = {
            k: v
            for k, v in notes[drive_id].items()
            if k not in IGNORED and k != "drive_id" and v not in (None, [], "")
        }
        now = {
            k: v
            for k, v in built.notes[drive_id].items()
            if k not in IGNORED and v not in (None, [], "")
        }
        fields = sorted(k for k in was.keys() | now.keys() if was.get(k) != now.get(k))
        if fields:
            lines.append(f"differs: {drive_id}: {', '.join(fields)}")
    rebuilt = set().union(*built.edges.values()) if built.edges else set()
    for label, extra in (
        ("edge missing from the live graph", rebuilt - edges),
        ("edge only in the live graph", edges - rebuilt),
    ):
        counts: dict[tuple[str, str], int] = {}
        for src, kind, _ in extra:
            counts[src, kind] = counts.get((src, kind), 0) + 1
        lines += [f"{label}: {src} {kind} x{n}" for (src, kind), n in sorted(counts.items())]
    return lines


async def build_in_memory(
    drive: Any, root_id: str, strict: bool, abstract: bool = False
) -> MemoryGraph:
    graph = MemoryGraph(strict, abstract and strict)
    state = await IndexerState.open(":memory:")
    try:
        await Indexer(drive, graph, state, root_id, v2=strict, abstract=abstract).bootstrap()
    finally:
        await state.close()
    return graph


async def run_live(settings: Any) -> list[str]:
    """Safe beside the running indexer (W2-11): its state file is never opened (the rebuild keeps its own in memory), the live
    graph is only read, and nothing is posted or recorded. A change the indexer applies meanwhile can show up as a difference."""
    from brain.indexer import IndexerError
    from brain.service import load_graph, open_drive

    if not settings.root_folder_id:
        raise IndexerError("BRAIN_ROOT_FOLDER_ID is not set (the Drive ID of the brain folder)")
    drive = open_drive(settings)
    graph = load_graph(settings)
    try:
        built = await build_in_memory(
            drive, settings.root_folder_id, settings.indexer_v2, settings.abstract
        )
        return diff(await graph.snapshot(), built)
    finally:
        await graph.close()
