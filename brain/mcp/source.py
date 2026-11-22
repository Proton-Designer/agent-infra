"""Where read_note gets note text: live from Drive, never from a cache."""

from __future__ import annotations

from typing import Protocol

from brain.model import DriveFile


class NoteSource(Protocol):
    """The slice of brain.drive.DriveClient that read_note needs (structurally compatible)."""

    async def get_file(self, file_id: str) -> DriveFile | None: ...
    async def download(self, file_id: str) -> bytes: ...
    async def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes: ...


class NotConfiguredSource:
    """Used until Drive is authorised (`brain auth`, NU-3): read_note says so plainly."""

    async def get_file(self, file_id: str) -> DriveFile | None:
        raise RuntimeError("Drive is not configured on this brain-mcp (run `brain auth`)")

    async def download(self, file_id: str) -> bytes:
        raise RuntimeError("Drive is not configured on this brain-mcp (run `brain auth`)")

    async def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes:
        raise RuntimeError("Drive is not configured on this brain-mcp (run `brain auth`)")


class Reindexer(Protocol):
    async def request(self, drive_id: str | None) -> bool: ...


class NullReindexer:
    async def request(self, drive_id: str | None) -> bool:
        return False  # no indexer attached: the tool reports "not queued"
