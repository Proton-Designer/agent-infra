"""The other parts of the Board, made up: domains (A), projects and `land` (B), sources and the queue (C). The queue works on
the real `sort_queue` table and does what hub/sources/queue.py does. What `land` makes is written to a table of its own inside
the caller's transaction, so that a rollback takes it along."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import aiosqlite
import pytest

from hub.db import migrate
from hub.db.conn import Database
from hub.items.sender import Config as SenderConfig
from hub.items.sender import Sender
from hub.items.store import iso, when
from hub.messages import attention
from hub.sorter import service
from hub.sorter.ports import Batch, Landed, Pointer, Ports, ProjectChoice, Sorted
from hub.sorter.service import Sorting
from hub.sorter.session import SorterDown
from tests.items.conftest import TZ, Crash, FakePush, local

__all__ = ["ACCOUNT", "MIN", "Crash", "House", "local"]

MIN = timedelta(minutes=1)
ACCOUNT = "/accounts/claude-sorting"


@dataclass(frozen=True)
class Domain:
    id: str
    path: str
    description: str = ""


@dataclass(frozen=True)
class Category:
    id: str
    name: str
    what: str = ""
    effect: str = "board"
    values: tuple[str, ...] = ()
    builtin: str | None = None


@dataclass(frozen=True)
class Choice:
    kind: str
    id: str


@dataclass(frozen=True, repr=False)
class Message:
    source_id: str
    outside_id: str
    thread_id: str
    at: datetime
    sender: str
    title: str
    text: str
    outgoing: bool = False
    unreadable: bool = False

    def __repr__(self) -> str:
        return f"Message({self.source_id}, {self.outside_id})"


class SourceError(Exception):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


@dataclass
class Faults:
    """Where the process dies, or a part fails: named points, each once."""

    die: set[str] = field(default_factory=set)
    fail: set[str] = field(default_factory=set)

    def at(self, point: str) -> None:
        if point in self.die:
            self.die.remove(point)
            raise Crash
        if point in self.fail:
            self.fail.remove(point)
            raise RuntimeError("a fault")


@dataclass
class Domains:
    every: list[Domain] = field(
        default_factory=lambda: [
            Domain("school", "School", "courses and students"),
            Domain("work", "Work", "the university"),
            Domain("yuen", "Business / Yuen AI", "clients of Yuen AI"),
        ]
    )
    kinds: list[Category] = field(default_factory=list)

    async def tree(self, c: aiosqlite.Connection) -> list[Domain]:
        return list(self.every)

    async def categories(self, c: aiosqlite.Connection) -> list[Category]:
        return list(self.kinds)

    async def choices(self, c: aiosqlite.Connection) -> list[Choice]:
        return [Choice("me", "ayman"), Choice("agent", "alpha")]


@dataclass
class Projects:
    faults: Faults
    every: list[ProjectChoice] = field(
        default_factory=lambda: [ProjectChoice("p-grant", "Grant report", "work")]
    )
    lands: list[Sorted] = field(default_factory=list)  # also of transactions that were undone

    async def open_projects(self, c: aiosqlite.Connection) -> list[ProjectChoice]:
        return list(self.every)

    async def land(self, c: aiosqlite.Connection, s: Sorted, now: datetime) -> Landed:
        self.faults.at("land")
        self.lands.append(s)
        project = s.project_id or (f"new-{len(self.lands)}" if s.new_name else None)
        await c.execute(
            "INSERT INTO fake_landed(verdict, project_id, ids) VALUES (?,?,?)",
            (s.verdict, project, json.dumps([a[1] for a in s.aliases])),
        )
        self.faults.at("after_land")
        return Landed(project)


@dataclass
class Sources:
    """`texts` is the world outside: a message that is not in it was deleted."""

    faults: Faults
    texts: dict[tuple[str, str], Message] = field(default_factory=dict)
    broken: dict[str, str] = field(default_factory=dict)  # source id -> kind of SourceError
    fetched: list[list[str]] = field(default_factory=list)

    async def build(self, db: Database, source_id: str) -> Sources:
        return self

    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]:
        self.faults.at("fetch")
        if kind := self.broken.get(pointers[0].source_id):
            raise SourceError(kind)
        self.fetched.append([p.outside_id for p in pointers])
        keys = ((p.source_id, p.outside_id) for p in pointers)
        return [self.texts[k] for k in keys if k in self.texts]


@dataclass
class Queue:
    faults: Faults

    async def take(self, c, now, quiet, longest, limit, batch_id) -> list[Pointer]:
        on = "source_id IN (SELECT id FROM sources WHERE state='on')"
        async with c.execute(
            f"SELECT source_id, thread_id, COUNT(*) AS n FROM sort_queue WHERE state IN ('waiting','taken') AND {on}"
            " GROUP BY source_id, thread_id HAVING SUM(state='taken')=0 AND SUM(COALESCE(not_before,'') > ?)=0"
            " AND (MAX(arrived_at) <= ? OR MIN(queued_at) <= ?)"
            " ORDER BY MIN(queued_at), MIN(arrived_at), source_id, thread_id",
            (iso(now), iso(now - quiet), iso(now - longest)),
        ) as cur:
            ready = list(await cur.fetchall())
        out: list[Pointer] = []
        for r in ready:
            if out and len(out) + r["n"] > limit:
                break
            key = (r["source_id"], r["thread_id"])
            async with c.execute(
                "SELECT * FROM sort_queue WHERE source_id=? AND thread_id=? AND state='waiting'"
                " ORDER BY arrived_at, outside_id",
                key,
            ) as cur:
                rows = list(await cur.fetchall())
            await c.execute(
                "UPDATE sort_queue SET state='taken', batch_id=?, not_before=NULL WHERE source_id=?"
                " AND thread_id=? AND state='waiting'",
                (batch_id, *key),
            )
            for x in rows:
                at = when(x["arrived_at"])
                assert at
                out.append(Pointer(x["source_id"], x["outside_id"], x["thread_id"], at))
            if len(out) >= limit:
                break
        self.faults.at("take")
        return out

    async def done(self, c, batch_id) -> int:
        self.faults.at("done")
        cur = await c.execute(
            "UPDATE sort_queue SET state='done' WHERE batch_id=? AND state='taken'", (batch_id,)
        )
        self.faults.at("after_done")
        return cur.rowcount

    async def give_back(self, c, batch_id, not_before, code) -> int:
        cur = await c.execute(
            "UPDATE sort_queue SET state='waiting', batch_id=NULL, attempts=attempts+1, not_before=?,"
            " last_error=? WHERE batch_id=? AND state='taken'",
            (iso(not_before), code, batch_id),
        )
        return cur.rowcount

    async def drop(self, c, pointers, code) -> int:
        for p in pointers:
            await c.execute(
                "UPDATE sort_queue SET state='dropped', last_error=? WHERE source_id=? AND outside_id=?",
                (code, p.source_id, p.outside_id),
            )
        return len(pointers)

    async def oldest_waiting(self, c) -> datetime | None:
        async with c.execute(
            "SELECT MIN(queued_at) AS at FROM sort_queue WHERE state IN ('waiting','taken')"
            " AND source_id IN (SELECT id FROM sources WHERE state='on')"
        ) as cur:
            row = await cur.fetchone()
        return when(row["at"]) if row else None


def answer(key: str, **more: Any) -> dict[str, Any]:
    out = {
        "key": key,
        "verdict": "task",
        "domain_id": "yuen",
        "project_id": None,
        "new_project": "Client question",
        "summary": "A client asks something",
        "why": "it is from a client",
        "sure": True,
        "categories": [],
        "guesses": [],
    }
    return {**out, **more}


@dataclass
class FakeSorter:
    faults: Faults
    say: Callable[[Batch], Any] | None = None
    down: list[str] = field(default_factory=list)  # one SorterDown per call, first first
    bad: set[str] = field(default_factory=set)  # a batch with this outside id crashes the session
    always: str | None = None  # every session fails like this
    batches: list[Batch] = field(default_factory=list)
    accounts: list[str] = field(default_factory=list)

    async def sort(self, batch: Batch) -> list[dict[str, Any]]:
        self.batches.append(batch)
        self.faults.at("sort")
        if self.always:
            raise SorterDown(self.always)  # pyright: ignore[reportArgumentType]
        if self.down:
            raise SorterDown(self.down.pop(0))  # pyright: ignore[reportArgumentType]
        if any(m.outside_id in self.bad for c in batch.conversations for m in c.messages):
            raise SorterDown("crash")
        out = self.say(batch) if self.say else [answer(c.key) for c in batch.conversations]
        self.faults.at("after_sort")
        return out

    def seen(self) -> list[list[str]]:
        """The outside ids of each session."""
        return [[m.outside_id for c in b.conversations for m in c.messages] for b in self.batches]


class House:
    def __init__(self, db: Database, now: datetime) -> None:
        self.db, self.now = db, now
        self.faults = Faults()
        self.domains = Domains()
        self.projects = Projects(self.faults)
        self.sources = Sources(self.faults)
        self.queue = Queue(self.faults)
        self.sorter = FakeSorter(self.faults)
        self.push = FakePush(now)
        self.busy = False  # memory pressure
        self.restart()

    def restart(self) -> None:
        self.sender = Sender(self.db, self.push, SenderConfig(mode="on", tz=TZ))
        self.sorting = Sorting(
            self.db,
            Ports(self.domains, self.projects, self.sources, self.queue),
            self.sender,
            service.Config(mode="on", accounts=(ACCOUNT,), tz=TZ),
            make_sorter=self._make,
            memory_high=self._memory,
        )

    def _make(self, account: str) -> FakeSorter:
        self.sorter.accounts.append(account)
        return self.sorter

    async def _memory(self) -> bool:
        return self.busy

    async def state(self, key: str, value: str) -> None:
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,'','test')"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    async def source(self, source_id: str = "mail", kind: str = "gmail", state: str = "on") -> None:
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO sources(id, kind, label, account, state, collector, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (source_id, kind, f"My {kind}", source_id, state, f"{kind}:{source_id}", iso(self.now), iso(self.now)),
            )  # fmt: skip

    async def arrive(
        self,
        outside_id: str,
        thread: str | None = None,
        *,
        source: str = "mail",
        text: str = "Could you send the figures?",
        title: str = "Figures",
        sender: str = "Dana <dana@bluekite.example>",
        at: datetime | None = None,
        outgoing: bool = False,
    ) -> None:
        at, thread = at or self.now, thread or f"t-{outside_id}"
        self.sources.texts[source, outside_id] = Message(
            source, outside_id, thread, at, sender, title, text, outgoing
        )
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO sort_queue(source_id, outside_id, thread_id, arrived_at, queued_at) VALUES (?,?,?,?,?)",
                (source, outside_id, thread, iso(at), iso(self.now)),
            )

    async def turn(self, after: timedelta = timedelta(0)) -> None:
        self.now += after
        self.push.advance(self.now)
        try:
            await self.sorting.turn(self.now)
        except Crash:
            self.restart()
        except RuntimeError as e:  # a fault outside a batch: the loop logs it and goes on
            if str(e) != "a fault":
                raise

    async def rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in await self.db.fetchall(sql, args)]

    async def results(self) -> list[dict[str, Any]]:
        return await self.rows("SELECT * FROM sort_results ORDER BY sorted_at, id")

    async def landed(self) -> list[dict[str, Any]]:
        return await self.rows("SELECT * FROM fake_landed ORDER BY rowid")

    async def queued(self) -> dict[str, str]:
        return {r["outside_id"]: r["state"] for r in await self.rows("SELECT * FROM sort_queue")}

    async def batches(self) -> list[dict[str, Any]]:
        return await self.rows("SELECT * FROM sort_batches ORDER BY started_at, id")

    def told(self) -> list[str]:
        return [text for _, push_id, text in self.push.phone if push_id != "hub-quiet"]


@pytest.fixture(autouse=True)
def quiet_hours(monkeypatch):
    monkeypatch.setattr(attention, "ON", True)
    monkeypatch.setattr(attention, "BUDGET", 8)
    monkeypatch.setattr(attention, "QUIET", ("23:00", "07:00"))
    monkeypatch.setattr(attention, "TZ", TZ)


async def make_db(path: str) -> Database:
    d = await Database.open(path)
    await migrate.migrate(d)
    await migrate.seed(d)
    async with d.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at)"
            " VALUES ('ayman','human','permanent','owner','2026-01-01T00:00:00.000Z')"
        )
        await c.execute("INSERT INTO presence(agent_id) VALUES ('ayman')")
        await c.execute("CREATE TABLE fake_landed(verdict TEXT, project_id TEXT, ids TEXT)")
    return d


@pytest.fixture
async def db(tmp_path) -> AsyncIterator[Database]:
    d = await make_db(str(tmp_path / "hub.db"))
    yield d
    await d.close()


@pytest.fixture
async def house(db) -> House:
    """10:00 on a winter Wednesday, sorting on, an account chosen, one mail source."""
    h = House(db, local(10))
    await h.state(service.ACCOUNT_KEY, ACCOUNT)
    await h.source()
    return h
