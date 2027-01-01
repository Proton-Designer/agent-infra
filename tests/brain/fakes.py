"""In-memory GraphSink for indexer tests (TASK-012 provides the Neo4j one)."""

from __future__ import annotations

from dataclasses import dataclass, field

from brain.model import DriveFile, ParsedNote
from brain.ports import IndexerRun


@dataclass
class FakeGraph:
    notes: dict[str, tuple[DriveFile, ParsedNote]] = field(default_factory=dict)
    folders: dict[str, tuple[str, str, str | None]] = field(default_factory=dict)
    runs: list[IndexerRun] = field(default_factory=list)
    log: list[tuple[str, str]] = field(default_factory=list)
    fail_upserts: int = 0  # raise on the next N upsert_note calls (simulates a Neo4j failure)
    stub_merges: int = 0

    async def ensure_schema(self) -> None:
        self.log.append(("schema", ""))

    async def upsert_folder(
        self, drive_id: str, name: str, path: str, parent_id: str | None
    ) -> None:
        self.folders[drive_id] = (name, path, parent_id)

    async def delete_folder(self, drive_id: str) -> None:
        self.folders.pop(drive_id, None)
        self.log.append(("delete_folder", drive_id))

    async def upsert_note(self, file: DriveFile, note: ParsedNote) -> None:
        if self.fail_upserts > 0:
            self.fail_upserts -= 1
            raise RuntimeError("neo4j unavailable")
        self.notes[file.drive_id] = (file, note)
        self.log.append(("upsert", file.drive_id))

    async def delete_note(self, drive_id: str) -> None:
        self.notes.pop(drive_id, None)
        self.log.append(("delete", drive_id))

    async def tombstone_note(self, drive_id: str) -> None:
        self.notes.pop(drive_id, None)
        self.log.append(("tombstone", drive_id))

    async def forget_tombstone(self, drive_id: str) -> None:
        self.log.append(("forget_tombstone", drive_id))

    async def purge_tombstones(self, days: int) -> None:
        pass

    async def touch_note(self, file: DriveFile) -> None:
        self.log.append(("touch", file.drive_id))

    async def isolate_ambiguous(self) -> list[list[str]]:
        return []

    view: tuple = field(default_factory=lambda: ({}, []))

    async def detector_view(self):
        return self.view

    async def resolve_stubs(self) -> int:
        return self.stub_merges

    async def record_run(self, run: IndexerRun) -> None:
        self.runs.append(run)

    async def note_count(self) -> int:
        return len(self.notes)

    async def clear_all(self) -> None:
        self.notes.clear()
        self.folders.clear()
        self.log.append(("clear_all", ""))

    async def close(self) -> None:
        self.log.append(("close", ""))

    # convenience for assertions
    def titles(self) -> set[str]:
        return {n.title for _, n in self.notes.values()}

    def by_title(self, title: str) -> ParsedNote:
        return next(n for _, n in self.notes.values() if n.title == title)

    def upserts(self) -> int:
        return sum(1 for k, _ in self.log if k == "upsert")
