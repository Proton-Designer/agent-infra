"""Where the sorter meets the other parts of the Board (docs/board/DESIGN.md section 4): the shapes it needs, and no more.

Domains and owners are part A's, projects and `land` part B's, sources and the queue part C's. Everything that takes `c` runs in
the caller's open transaction."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

import aiosqlite

from hub.db.conn import Database
from hub.sources.base import Pointer

Verdict = Literal["task", "context", "skip", "unclear"]
VERDICTS: tuple[Verdict, ...] = ("task", "context", "skip", "unclear")


# ---- A: hub/domains ---------------------------------------------------------------------------
class Domain(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def path(self) -> str: ...  # "Business / Yuen AI"
    @property
    def description(self) -> str: ...


class Category(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def what(self) -> str: ...
    @property
    def effect(self) -> str: ...
    @property
    def values(self) -> Sequence[str]: ...
    @property
    def builtin(self) -> str | None: ...


class Choice(Protocol):
    """What the owner menu offers."""

    @property
    def kind(self) -> str: ...
    @property
    def id(self) -> str: ...


class Domains(Protocol):
    async def tree(self, c: aiosqlite.Connection) -> Sequence[Domain]: ...
    async def categories(self, c: aiosqlite.Connection) -> Sequence[Category]: ...
    async def choices(self, c: aiosqlite.Connection) -> Sequence[Choice]: ...


# ---- B: hub/projects --------------------------------------------------------------------------
@dataclass(frozen=True)
class ProjectChoice:
    id: str
    name: str
    domain_id: str | None = None
    unclear: bool = False  # it still waits for Ayman to say what it is


@dataclass(frozen=True)
class Sorted:
    """One conversation, checked (hub/sorter/check.py)."""

    verdict: Verdict
    domain_id: str | None
    project_id: str | None
    new_name: str | None
    summary: str
    why: str
    sure: bool
    categories: tuple[str, ...]
    aliases: tuple[tuple[str, str], ...]  # (source id, outside id) of every message
    sources: tuple[str, ...]  # source ids
    guesses: tuple[str, ...]  # domain ids
    at: datetime


@dataclass(frozen=True)
class Landed:
    project_id: str | None = None


class Projects(Protocol):
    async def open_projects(self, c: aiosqlite.Connection) -> Sequence[ProjectChoice]: ...
    async def land(self, c: aiosqlite.Connection, s: Sorted, now: datetime) -> Landed: ...


class NoProjects:
    """Until projects exist (part B): nothing to choose from and nowhere to land. With it `on` works like the trial."""

    ready = False

    async def open_projects(self, c: aiosqlite.Connection) -> Sequence[ProjectChoice]:
        return ()

    async def land(self, c: aiosqlite.Connection, s: Sorted, now: datetime) -> Landed:
        raise RuntimeError("no projects yet")


# ---- C: hub/sources ---------------------------------------------------------------------------
# The shapes of hub/sources/base.py; `queue` and `registry.Sources` there are what `Queue` and `Sources` describe.
class Message(Protocol):
    """In memory only."""

    @property
    def source_id(self) -> str: ...
    @property
    def outside_id(self) -> str: ...
    @property
    def thread_id(self) -> str: ...
    @property
    def at(self) -> datetime: ...
    @property
    def sender(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def text(self) -> str: ...
    @property
    def outgoing(self) -> bool: ...
    @property
    def unreadable(self) -> bool: ...


class Source(Protocol):
    async def fetch(self, pointers: Sequence[Pointer]) -> Sequence[Message]:
        """The words again; a deleted one is left out."""
        ...


class Sources(Protocol):
    """hub/sources/registry.Sources"""

    async def build(self, db: Database, source_id: str) -> Source: ...


class Queue(Protocol):
    async def take(
        self,
        c: aiosqlite.Connection,
        now: datetime,
        quiet: timedelta,
        longest: timedelta,
        limit: int,
        batch_id: str,
    ) -> list[Pointer]:
        """Whole conversations of sources that are on, the longest waiting first."""
        ...

    async def done(self, c: aiosqlite.Connection, batch_id: str) -> int: ...
    async def give_back(
        self, c: aiosqlite.Connection, batch_id: str, not_before: datetime, code: str
    ) -> int:
        """All the batch holds waits again; counted as an attempt."""
        ...

    async def drop(
        self, c: aiosqlite.Connection, pointers: Sequence[Pointer], code: str
    ) -> int: ...
    async def oldest_waiting(self, c: aiosqlite.Connection) -> datetime | None: ...


@dataclass(frozen=True)
class Ports:
    domains: Domains
    projects: Projects
    sources: Sources
    queue: Queue


# ---- what one session is given ------------------------------------------------------------------
@dataclass(frozen=True)
class Conversation:
    key: str  # c1, c2 ...: nothing of the message
    messages: tuple[Message, ...] = field(repr=False)
    kind: str = "gmail"  # of the source
    source_id: str = ""
    where: str = field(default="", repr=False)  # the source's label, and the chat's name
    before: tuple[dict[str, Any], ...] = field(default=(), repr=False)  # how this thread was sorted
    # where this sender's messages went: {verdict, domain_id, times, confirmed}
    sender_before: tuple[dict[str, Any], ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class Batch:
    conversations: tuple[Conversation, ...]
    domains: tuple[Domain, ...] = field(default=(), repr=False)
    projects: tuple[ProjectChoice, ...] = field(default=(), repr=False)
    categories: tuple[Category, ...] = field(default=(), repr=False)
    corrections: tuple[dict[str, Any], ...] = field(default=(), repr=False)
    rules: str = field(default="", repr=False)  # Ayman's own, in their words
