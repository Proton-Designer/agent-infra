"""Interfaces between the indexer and the rest of the brain.

`GraphSink` is what the indexer needs from the graph layer (brain/graph.py, TASK-012 implements
it over Neo4j; tests use an in-memory fake). Keeping it narrow means the indexer never builds
Cypher and the graph never talks to Drive.

Contract notes for implementers:
- Every call is idempotent: the indexer may replay a batch after a crash (it persists its Drive
  page token only after a batch commits).
- `upsert_note` is ONE transaction: MERGE the :Note by `file.drive_id`, set its properties, delete
  its old outgoing LINKS_TO / relation / HAS_TAG / IN_FOLDER / IN_DOMAIN edges, recreate them from
  `note`, and, if a :Stub with the note's title or an alias exists, move the stub's incoming edges
  onto the note and delete the stub. Relationship types come only from RELATION_WHITELIST.
- `delete_note` DETACH DELETEs the note; notes that linked to it get a :Stub in its place.
- Pointers only: nothing here carries a note body.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from brain.model import DriveFile, ParsedNote


@dataclass
class IndexerRun:
    """One bootstrap or poll batch (becomes an :IndexerRun node)."""

    id: str
    kind: str  # "bootstrap" | "poll"
    started_at: str
    finished_at: str | None = None
    changes: int = 0  # notes upserted or deleted
    errors: int = 0  # files recorded with a parse_error / download failure
    warnings: list[str] = field(default_factory=list)  # e.g. duplicate_title: "<title>"


class GraphSink(Protocol):
    async def ensure_schema(self) -> None:
        """Create constraints and indexes if missing (idempotent)."""
        ...

    async def upsert_folder(
        self, drive_id: str, name: str, path: str, parent_id: str | None
    ) -> None:
        """MERGE a :Folder; `parent_id` is its parent folder inside the brain (None for the root)."""
        ...

    async def delete_folder(self, drive_id: str) -> None: ...

    async def upsert_note(self, file: DriveFile, note: ParsedNote) -> None:
        """One transaction per note; see the module docstring."""
        ...

    async def delete_note(self, drive_id: str) -> None: ...

    # Indexer v2 only (TASK-218, BRAIN_INDEXER_V2):
    async def tombstone_note(self, drive_id: str) -> None:
        """delete_note, then leave a marker (id and time, not a :Note) for 30 days."""
        ...

    async def forget_tombstone(self, drive_id: str) -> None: ...

    async def purge_tombstones(self, days: int) -> None: ...

    async def touch_note(self, file: DriveFile) -> None:
        """Content unchanged: move md5 / modified_time / size only."""
        ...

    async def isolate_ambiguous(self) -> list[list[str]]:
        """Unlink edges made through names several notes hold; returns those groups of drive ids."""
        ...

    async def detector_view(
        self,
    ) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str, str | None, str | None]]]:
        """TASK-226, read only: (note properties by id, (source, type, target id | None, stub name | None))."""
        ...

    async def resolve_stubs(self) -> int:
        """Merge any stub whose name now matches a note title/alias; returns how many."""
        ...

    async def record_run(self, run: IndexerRun) -> None: ...

    async def note_count(self) -> int:
        """How many notes the graph holds (brain/refill.py asks after every poll: keep it cheap)."""
        ...

    async def clear_all(self) -> None:
        """Drop every node and edge the brain owns (for `brain rebuild`)."""
        ...
