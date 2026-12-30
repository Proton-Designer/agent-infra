"""The shapes of a source (docs/board/DESIGN.md section 4C).

A Pointer is all that is stored of a new mail, event or file: ids and a time. A Message holds its words and lives in memory
only, from `fetch` until the batch is sorted: its repr shows ids, so that no log line, exception or test output can quote it."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from hub.db.conn import Database

SourceKind = Literal["gmail", "calendar", "drive", "imessage"]
ErrorKind = Literal["signed_out", "rate_limited", "transient", "gone"]


@dataclass(frozen=True)
class Pointer:
    source_id: str
    outside_id: str  # the source's own id of the thing; a new one for every change that is news
    thread_id: str  # the conversation: sorted in one go
    arrived_at: datetime  # aware


@dataclass(frozen=True, repr=False)
class Message:
    source_id: str
    outside_id: str
    thread_id: str
    at: datetime
    sender: str  # outside words, like `title` and `text`
    title: str
    text: str
    outgoing: bool = False
    unreadable: bool = (
        False  # it is there, but something odd kept its words away: he is told, it is not dropped
    )

    def __repr__(self) -> str:
        return f"Message({self.source_id}, {self.outside_id}, thread={self.thread_id})"


class SourceError(Exception):
    """`kind` says what to do, `code` is our own short word. Never the source's own text."""

    def __init__(self, kind: ErrorKind, code: str) -> None:
        super().__init__(code)
        self.kind, self.code = kind, code


class Source(Protocol):
    async def poll(self, db: Database, now: datetime) -> None:
        """One pass: new pointers (queue.put) and the cursor in ONE transaction. Raises SourceError."""
        ...

    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]:
        """The words again, when they are sorted. One that is gone is left out. Raises SourceError."""
        ...
