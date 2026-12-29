"""A small world for the board: a calendar, a mailbox, a push service that is not on the Mini, a phone, and a clock."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pytest

from hub.db import migrate
from hub.db.conn import Database
from hub.items import store
from hub.items.sender import QUIET_ID, Config, Sender, Unreachable
from hub.messages import attention

TZ = "America/Chicago"
MIN = timedelta(minutes=1)
CAL = "main@example.test"
STEP, IDLE = timedelta(seconds=30), timedelta(minutes=5)


def local(
    hour: int, minute: int = 0, *, day: int = 10, month: int = 2, second: int = 0
) -> datetime:
    """A wall-clock time in Ayman's zone, as UTC."""
    return datetime(2027, month, day, hour, minute, second, tzinfo=ZoneInfo(TZ)).astimezone(UTC)


class Crash(BaseException):
    """The process dies here: nothing after it runs, not even an `except Exception`."""


@dataclass
class FakePush:
    """The push service. It keeps its clock and its schedule when the Mini is off."""

    now: datetime
    held: dict[str, tuple[datetime, str]] = field(default_factory=dict)
    phone: list[tuple[datetime, str, str]] = field(default_factory=list)  # (when, push id, text)
    crash: str | None = None  # "before" | "after": once, at the next send
    down: bool = False
    answer_lost: bool = False  # the message arrives, its answer does not
    sends: list[str] = field(default_factory=list)
    high: set[str] = field(default_factory=set)
    channel: bool = True  # Ayman has an ntfy wake

    def advance(self, now: datetime) -> None:
        self.now = now
        for push_id, (at, text) in sorted(self.held.items(), key=lambda h: h[1][0]):
            if at <= now:
                del self.held[push_id]
                self.phone.append((at, push_id, text))

    def _up(self) -> None:
        if self.down:
            raise Unreachable("http_error")

    async def ready(self) -> bool:
        return self.channel

    async def send(self, push_id: str, text: str, at: datetime | None, critical: bool) -> None:
        self._up()
        crash = None if push_id == QUIET_ID else self.crash
        if crash:
            self.crash = None
        if crash == "before":
            raise Crash
        if push_id != QUIET_ID:
            self.sends.append(push_id)
        if critical:
            self.high.add(push_id)
        self.held.pop(push_id, None)
        if at is not None:
            assert at - self.now >= timedelta(seconds=10), "the service refuses less than 10 s"
            assert at - self.now <= timedelta(days=3), "the service refuses more than 3 days"
            self.held[push_id] = (at, text)
        else:
            self.phone.append((self.now, push_id, text))
        if crash == "after":
            raise Crash
        if self.answer_lost:
            self.answer_lost = False
            raise Unreachable("http_error")

    async def cancel(self, push_id: str) -> None:
        self._up()
        self.held.pop(push_id, None)

    async def find(self, push_id: str) -> bool:
        self._up()
        return push_id in self.held or any(p[1] == push_id for p in self.phone)


@dataclass
class Ev:
    id: str
    start: datetime
    title: str = "Blue Kite call"
    cal: str = CAL
    uid: str = ""
    critical: bool = False
    all_day: bool = False
    alert: bool = True
    place: str = ""
    updated: datetime | None = None
    rsvps: int = 0
    first_start: datetime | None = None

    def __post_init__(self) -> None:
        self.uid = self.uid or f"uid-{self.id}"
        self.first_start = self.start

    def seen(self) -> store.Seen:
        assert self.first_start
        return store.Seen(
            kind="calendar",
            aliases=(
                store.calendar_alias(self.cal, self.id),
                store.ical_alias(self.uid, self.first_start),
            ),
            seen_at=self.updated or datetime(2027, 1, 1, tzinfo=UTC),
            severity="critical" if self.critical else "ordinary",
            title=self.title,
            start_at=self.start,
            end_at=self.start + timedelta(minutes=30),
            all_day=self.all_day,
            place=self.place,
            detail={"google_alert": self.alert, "rsvps": self.rsvps},
        )


@dataclass
class World:
    db: Database
    push: FakePush
    now: datetime
    mode: str = "on"
    events: list[Ev] = field(default_factory=list)
    mail: list[tuple[datetime, store.Seen]] = field(default_factory=list)
    mini: bool = True
    calendar_ok: bool = True
    mail_ok: bool = True
    titles: bool = True
    answers: bool = True  # he presses "got it" on a critical notice when he sees it

    def __post_init__(self) -> None:
        self.sender = self._sender()

    def _sender(self) -> Sender:
        return Sender(self.db, self.push, Config(mode=self.mode, tz=TZ, titles=self.titles))

    async def watch(self, *names: str) -> None:
        async with self.db.write() as c:
            for name in names or ("calendar", "mail"):
                await store.collector_on(c, name, self.now)

    async def see(self, seen: store.Seen) -> store.Result:
        async with self.db.write() as c:
            result = await store.upsert(c, seen, self.now)
            await self.sender.plan(c, result, self.now)
        return result

    async def _calendar(self) -> None:
        span = (self.now - timedelta(hours=1), self.now + timedelta(days=30))
        for cal in {e.cal for e in self.events} | {CAL}:
            here = [e for e in self.events if e.cal == cal and span[0] <= e.start < span[1]]
            listing = store.FullListing(
                calendar_id=cal,
                since=span[0],
                until=span[1],
                event_ids=frozenset(e.id for e in here),
                complete=True,
            )
            async with self.db.write() as c:
                for e in here:
                    result = await store.upsert(c, e.seen(), self.now)
                    await self.sender.plan(c, result, self.now)
                gone = await store.suspects(c, listing)  # asked for by id: really gone
                for result in await store.cancel_missing(c, listing, gone, self.now):
                    await self.sender.plan(c, result, self.now)
        async with self.db.write() as c:
            await store.collector_ok(c, "calendar", self.now)

    async def _mail(self) -> None:
        for due in [m for m in self.mail if m[0] <= self.now]:
            await self.see(due[1])
            self.mail.remove(due)  # only once it is stored: a crash does not lose a mail
        async with self.db.write() as c:
            await store.collector_ok(c, "mail", self.now)

    async def step(self) -> None:
        self.push.advance(self.now)
        if not self.mini:
            return
        try:
            if self.calendar_ok and self.now.second == 0:
                await self._calendar()
            if self.mail_ok:
                await self._mail()
            await self.sender.tick(self.now)
            await self._answer()
        except Crash:
            self.sender = self._sender()  # restarted

    async def _answer(self) -> None:
        if self.answers:
            for r in await self.db.fetchall(
                "SELECT DISTINCT item_id FROM item_outbox WHERE state='sent' AND critical=1 AND ack IS NULL"
            ):
                await self.sender.ack(r["item_id"], "got_it", self.now)

    async def run(self, until: datetime) -> None:
        """Every 30 s while something is going on (a test changes the world between two runs), every 5 min otherwise. The
        phone gets what the push service holds at its own time either way."""
        busy = self.now + 3 * MIN
        while self.now < until:
            if any(due <= self.now for due, _ in self.mail):
                busy = self.now + 3 * MIN
            await self.step()
            if self.now < busy:
                self.now += STEP
                continue
            idle = self.now - (self.now - datetime(2027, 1, 1, tzinfo=UTC)) % IDLE + IDLE
            self.now = min([idle, until, *(due for due, _ in self.mail if due > self.now)])

    def told(self, since: datetime | None = None) -> list[tuple[datetime, str]]:
        """What the phone showed, without the quiet push."""
        return [
            (at, text)
            for at, push_id, text in self.push.phone
            if push_id != QUIET_ID and (since is None or at >= since)
        ]

    async def digest(self, *lines: str) -> str:
        """The digest of exactly these lines, each with the number of the item it is about."""
        out = ["Digest:"]
        for line in lines:
            row = await self.db.fetchone(
                "SELECT i.id FROM item_outbox o JOIN items i ON i.id=o.item_id WHERE o.full=? AND i.kind != 'system'",
                (line,),
            )
            assert row is not None, line
            out.append(f"{line} #{row['id'][-6:]}")
        return "\n".join(out)

    async def lines(self) -> list[tuple[datetime | None, str]]:
        """His system DM: when each line rang (None = it did not), and its text."""
        rows = await self.db.fetchall(
            "SELECT a.pushed_at, m.body FROM messages m LEFT JOIN attention_items a ON a.seq=m.seq"
            " WHERE m.room_id='dm:ayman:system' ORDER BY m.seq"
        )
        return [(store.when(r["pushed_at"]), r["body"]) for r in rows]

    async def one_line_per_push(self) -> None:
        """Everything the phone showed is in his DM once, as pushed; nothing in the DM says pushed that was not."""
        rows = await self.db.fetchall(
            "SELECT subject_key, COUNT(*) AS n, MAX(state) AS state FROM attention_items GROUP BY subject_key"
        )
        assert [r["subject_key"] for r in rows if r["n"] != 1] == []
        pushed = {r["subject_key"].split(":")[1] for r in rows if r["state"] == "pushed"}
        assert pushed == {push_id for _, push_id, _ in self.push.phone}

    def quiet(self) -> list[datetime]:
        return [at for at, push_id, _ in self.push.phone if push_id == QUIET_ID]

    async def rows(self, sql: str = "SELECT * FROM item_outbox ORDER BY id") -> list[Any]:
        return await self.db.fetchall(sql)

    async def items(self) -> list[Any]:
        return await self.db.fetchall(
            "SELECT * FROM items WHERE kind != 'system' ORDER BY created_at, id"
        )


@pytest.fixture(autouse=True)
def quiet_hours(monkeypatch):
    monkeypatch.setattr(attention, "ON", True)
    monkeypatch.setattr(attention, "BUDGET", 8)
    monkeypatch.setattr(attention, "QUIET", ("23:00", "07:00"))
    monkeypatch.setattr(attention, "TZ", TZ)


@pytest.fixture
async def db(tmp_path) -> AsyncIterator[Database]:
    d = await Database.open(str(tmp_path / "hub.db"))
    await migrate.migrate(d)
    await migrate.seed(d)
    async with d.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at)"
            " VALUES ('ayman','human','permanent','owner','2026-01-01T00:00:00.000Z')"
        )
        await c.execute("INSERT INTO presence(agent_id) VALUES ('ayman')")
    yield d
    await d.close()


@pytest.fixture
async def world(db) -> World:
    """10:00 on an ordinary winter day, both collectors on, sending on."""
    now = local(10)
    w = World(db, FakePush(now), now)
    await w.watch()
    return w


def flight(
    seen_at: datetime,
    gate: str | None = None,
    *,
    start: datetime | None = None,
    status: str | None = None,
    title: str | None = None,
    severity: Literal["critical", "ordinary"] = "critical",
) -> store.Seen:
    detail: dict[str, Any] = {"flight": "AB1234"}
    if gate:
        detail["gate"] = gate
    if status:
        detail["status"] = status
    return store.Seen(
        kind="flight",
        aliases=(store.flight_alias("AB1234", "2027-02-10"),),
        seen_at=seen_at,
        severity=severity,
        start_at=start,
        title=title,
        detail=detail,
        outside=True,
    )
