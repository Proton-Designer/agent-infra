"""The sorter's turn: a batch of waiting conversations -> their words, in memory -> one session -> one transaction with the
results, what `land` makes of them (mode on; `shadow` only records) and the pointers marked done.

Mode `off | shadow | on` (hub_state `sorter_mode` overrides HUB_SORTER). Off: nothing is taken and nothing written; only what
is left from before still expires. No Claude account chosen (hub_state `sorter_account`, one of HUB_SORTER_ACCOUNTS): nothing
is sorted.

Nothing is lost and nothing lands twice: a batch is a row with a lease, taken with its pointers in one transaction. One that
died is given back when the lease has run out, and writes nothing if it comes back later.

A session that cannot be had (limit, offline, signed out) costs the messages nothing: everything waits, longer each time. One
that fails on a batch (crash, timeout) counts against it; after 3 the batch is halved each time, until the one bad conversation
is alone. That one becomes `unclear`, if a session with fixed words still works."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from hub import alive, clockguard
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.items import plan, store
from hub.items.plan import Notice
from hub.items.sender import Sender
from hub.items.store import iso, when
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError
from hub.sorter import alerts, check, learning, prompt
from hub.sorter.ports import (
    Batch,
    Conversation,
    Message,
    Pointer,
    Ports,
    ProjectChoice,
    Sorted,
)
from hub.sorter.session import ClaudeSorter, Sorter, SorterDown, born, end_left
from hub_teams.jobs import memory_pressure

log = logging.getLogger("hub.sorter")

MODES = ("off", "shadow", "on")
MODE_KEY, ACCOUNT_KEY = "sorter_mode", "sorter_account"
QUIET_KEY, EXAMPLES_KEY, KEEP_KEY = "sorter_quiet_min", "sorter_examples", "board_keep_days"
DOWN_KEY, ALERT_KEY = "sorter_down", "sorter_alert"
PROCESS_KEY = "sorter_process"  # the session that is running: its process id and when it began
QUIET_MIN, EXAMPLES, KEEP_DAYS = 5, 20, 90
LONGEST = timedelta(minutes=30)
TICK_S = 30
BATCH_POINTERS = 20  # messages (one longer conversation goes whole and is cut in the prompt)
TURN_S = 240.0  # no new batch is begun after this long in one turn
LEASE = timedelta(minutes=10)  # longer than all fetching and two sessions of one batch
FETCH_S = 120.0  # for all sources of a batch together
SOURCE_WAIT = timedelta(minutes=5)
TRIES = 3  # a batch that fails this often is halved from then on
# seconds, one failure after the other
CRASH_WAIT = (60, 120, 300, 600, 1800)
DOWN_WAIT = {
    "limit": (900, 1800),
    "offline": (60, 120, 300, 600, 1800),
    "signed_out": (300, 900, 1800),
    "crash": (300, 900, 1800),
    "timeout": (300, 900, 1800),
}
LATE = timedelta(hours=2)
NIGHT = time(3, 30)
ALERT_ALIAS = ("system", "sorter-waiting")
_WHY_LATE = {
    "limit": "the Claude plan's limit is reached",
    "offline": "Claude cannot be reached",
    "signed_out": "the Claude account is signed out",
    "no_account": "no Claude account is chosen",
}


@dataclass(frozen=True)
class Config:
    mode: str = "off"
    accounts: tuple[str, ...] = ()  # Claude config folders he may choose from
    tz: str = "America/Chicago"
    binary: str = "claude"
    # of one session. One: a hostile message then has no other conversation beside it whose answer it could sway. That costs
    # about 2,300 tokens in, 180 to 500 out and 3 to 4 s a conversation (measured on the Mini, 29 Dec 2026)
    conversations: int = 1


@dataclass(frozen=True)
class Skipped:
    id: str
    source_id: str
    sender: str
    summary: str
    why: str
    at: datetime


@dataclass
class _Work:
    """One taken batch."""

    id: str
    account: str
    pointers: list[Pointer]
    attempts: dict[tuple[str, str], int]  # by conversation
    conversations: list[Conversation] = field(default_factory=list)


@dataclass(frozen=True)
class _Probe:
    """Fixed words of the hub's own: does a session work at all?"""

    source_id: str = "probe"
    outside_id: str = "probe"
    thread_id: str = "probe"
    at: datetime = datetime(2026, 1, 1, tzinfo=UTC)
    sender: str = "the hub"
    title: str = "A test"
    text: str = "This is a test of the sorter. It does not matter."
    outgoing: bool = False
    unreadable: bool = False


async def pressure_high() -> bool:
    """Only when memory is critical (4). The Mini can be at "warn" (2) for hours with plenty free, and what waits here is one small
    session at a time: held at "warn", notes and messages would lie for half a day."""
    return await asyncio.to_thread(memory_pressure) >= 4


class Sorting:
    def __init__(
        self,
        db: Database,
        ports: Ports,
        sender: Sender,
        cfg: Config,
        *,
        make_sorter: Callable[[str], Sorter] | None = None,
        memory_high: Callable[[], Awaitable[bool]] = pressure_high,
    ) -> None:
        self.db, self.ports, self.sender, self.cfg = db, ports, sender, cfg
        self.make_sorter = make_sorter or (
            lambda account: ClaudeSorter(cfg.binary, account, began=self._began)
        )
        self.memory_high = memory_high
        self._cleaned: date | None = None
        self._looked = False  # for a session that an earlier hub left behind

    # ---- settings --------------------------------------------------------------------------------
    async def mode(self, c: aiosqlite.Connection | None = None) -> str:
        value = await (_state(c, MODE_KEY) if c else self._state(MODE_KEY))
        if value not in MODES:
            value = self.cfg.mode if self.cfg.mode in MODES else "off"
        if value == "on" and not getattr(self.ports.projects, "ready", True):
            return "shadow"  # nowhere to land yet: it only writes down what it would do
        return value

    async def account(self) -> str | None:
        value = await self._state(ACCOUNT_KEY)
        return value if value and value in self.cfg.accounts else None

    async def _state(self, key: str) -> str | None:
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
        return row["value"] if row else None

    async def _number(self, key: str, default: int, low: int, high: int) -> int:
        value = await self._state(key)
        try:
            return min(high, max(low, int(value))) if value else default
        except ValueError:
            return default

    # ---- the turn --------------------------------------------------------------------------------
    async def _began(self, pid: int) -> None:
        """Kept until the session is over: if the hub is killed meanwhile, the next one can end it."""
        if at := await born(pid):
            async with self.db.write() as c:
                await _keep(c, PROCESS_KEY, json.dumps({"pid": pid, "began": at}), datetime.now(UTC))  # fmt: skip

    async def _over(self) -> None:
        if await self._state(PROCESS_KEY) is not None:
            async with self.db.write() as c:
                await c.execute("DELETE FROM hub_state WHERE key=?", (PROCESS_KEY,))

    async def _left_behind(self) -> None:
        """Once, at the first turn: only the recorded process, and only if it is still the one that was recorded."""
        if self._looked:
            return
        self._looked = True
        old = _loads(await self._state(PROCESS_KEY), {})
        pid, began = old.get("pid"), old.get("began")
        if isinstance(pid, int) and isinstance(began, str) and await end_left(pid, began):
            log.warning("sorter: ended a session an earlier hub left running")
        await self._over()

    async def turn(self, now: datetime) -> None:
        await self._left_behind()
        if await self.mode() == "off":
            await self.clean(now)
            return
        await self._reclaim(now)
        await self.clean(now)
        clock = asyncio.get_running_loop().time
        began = clock()
        while (
            clock() - began < TURN_S
        ):  # what is ready goes one batch after the other, until one fails
            at = now + timedelta(seconds=clock() - began)
            work = await self._take(at)
            if work is None or not await self._run(work, at):
                break
        await self._watch(now)

    async def _reclaim(self, now: datetime) -> None:
        dead = "SELECT id FROM sort_batches WHERE state='running' AND lease_until <= ?"
        if not await self.db.fetchall(dead, (iso(now),)):
            return
        async with self.db.write() as c:
            for r in await _all(c, dead, (iso(now),)):
                await _release(c, r["id"])
                await _end(c, r["id"], "expired", "lease", now)
                log.warning("sorter: a batch did not come back, its messages wait again")

    async def _paused(self, account: str, now: datetime) -> bool:
        down = _loads(await self._state(DOWN_KEY), {})
        until = when(down.get("until"))
        return until is not None and until > now and down.get("account") == account

    async def _take(self, now: datetime) -> _Work | None:
        account = await self.account()
        if account is None or await self._paused(account, now):
            return None
        if await self.db.fetchone("SELECT 1 FROM sort_queue WHERE state='waiting' LIMIT 1") is None:
            return None
        if await self.memory_high():
            return None
        quiet = timedelta(minutes=await self._number(QUIET_KEY, QUIET_MIN, 0, 30))
        batch_id = new_id()
        async with self.db.write() as c:
            if await self.mode(c) == "off" or await _one(
                c, "SELECT 1 FROM sort_batches WHERE state='running' AND lease_until > ?", (iso(now),)
            ):  # fmt: skip
                return None  # one session at a time
            pointers = await self.ports.queue.take(c, now, quiet, LONGEST, BATCH_POINTERS, batch_id)
            if not pointers:
                return None
            work = await self._trim(c, batch_id, account, pointers)
            await c.execute(
                "INSERT INTO sort_batches(id, state, started_at, lease_until, conversations, messages, account)"
                " VALUES (?,'running',?,?,?,?,?)",
                (batch_id, iso(now), iso(now + LEASE), len(work.attempts), len(work.pointers),
                 os.path.basename(account.rstrip("/"))),
            )  # fmt: skip
        return work

    async def _trim(
        self, c: aiosqlite.Connection, batch_id: str, account: str, pointers: list[Pointer]
    ) -> _Work:
        """A few conversations; those a session failed on go by themselves, halved at every further failure."""
        tried = {
            (r["source_id"], r["thread_id"]): r["n"]
            for r in await _all(
                c,
                "SELECT source_id, thread_id, MAX(attempts) AS n FROM sort_queue WHERE batch_id=?"
                " GROUP BY source_id, thread_id",
                (batch_id,),
            )
        }
        order = list(dict.fromkeys((p.source_id, p.thread_id) for p in pointers))
        first = tried.get(order[0], 0)
        if first >= TRIES:
            size = max(1, self.cfg.conversations >> (first - TRIES + 1))
            keep = [k for k in order if tried.get(k, 0) == first][:size]
        else:
            keep = [k for k in order if tried.get(k, 0) < TRIES][: self.cfg.conversations]
        for key in order:
            if key not in keep:
                await _release(c, batch_id, key)
        return _Work(
            batch_id,
            account,
            [p for p in pointers if (p.source_id, p.thread_id) in keep],
            {k: tried.get(k, 0) for k in keep},
        )

    async def _run(self, work: _Work, now: datetime) -> bool:
        """False: no answer came, so the next batch waits for the next turn."""
        try:
            batch = await self._read(work, now)
            if batch is None:
                return True
            sorter, clock = self.make_sorter(work.account), asyncio.get_running_loop().time
            began = clock()
            try:
                raw = await sorter.sort(batch)
            finally:
                await self._over()
                await self._spent(work.id, getattr(sorter, "used", None), clock() - began)
            await self._finish(work, raw, now)
            return True
        except SorterDown as e:
            await self._down(work, e, now)
        except Exception as e:  # noqa: BLE001  never the message of an error: it may hold outside words
            log.error("sorter: a batch failed: %s", type(e).__name__)
            await self._down(work, SorterDown("crash"), now)
        return False

    # ---- the words -------------------------------------------------------------------------------
    async def _fetch(
        self, work: _Work, now: datetime
    ) -> dict[tuple[str, str], tuple[Message, str, str]]:
        """(source, outside id) -> the message, the source's kind and its name. A source that fails: its pointers wait."""
        got: dict[tuple[str, str], tuple[Message, str, str]] = {}
        clock = asyncio.get_running_loop().time
        until = clock() + FETCH_S
        for source_id in dict.fromkeys(p.source_id for p in work.pointers):
            wanted = [p for p in work.pointers if p.source_id == source_id]
            row = await self.db.fetchone("SELECT * FROM sources WHERE id=?", (source_id,))
            try:
                if row is None or row["state"] != "on":
                    raise LookupError("off")
                source = await self.ports.sources.build(self.db, source_id)
                found = await asyncio.wait_for(source.fetch(wanted), max(1.0, until - clock()))
            except Exception as e:  # noqa: BLE001  the source's words never go to a log
                log.warning("sorter: a source could not be read: %s", type(e).__name__)
                async with self.db.write() as c:
                    for key in dict.fromkeys((p.source_id, p.thread_id) for p in wanted):
                        await _release(c, work.id, key, now + SOURCE_WAIT, "source")
                work.pointers = [p for p in work.pointers if p.source_id != source_id]
                continue
            names = {
                r["chat_id"]: r["name"]
                for r in await self.db.fetchall(
                    "SELECT chat_id, name FROM source_chats WHERE source_id=?", (source_id,)
                )
            }
            ids = {p.outside_id: p for p in wanted}
            for m in found:
                if m.source_id == source_id and m.outside_id in ids:
                    chat = names.get(ids[m.outside_id].thread_id)
                    name = f"{row['label']}: {chat}" if chat else row["label"]
                    got[source_id, m.outside_id] = (m, row["kind"], name)
        return got

    async def _read(self, work: _Work, now: datetime) -> Batch | None:
        got = await self._fetch(work, now)
        gone = [p for p in work.pointers if (p.source_id, p.outside_id) not in got]
        if gone:
            async with self.db.write() as c:
                if not await _running(c, work.id):
                    return None
                await self.ports.queue.drop(c, gone, "gone")
        threads: dict[tuple[str, str], list[tuple[Message, str, str]]] = {}
        for p in work.pointers:
            if (p.source_id, p.outside_id) in got:
                threads.setdefault((p.source_id, p.thread_id), []).append(
                    got[p.source_id, p.outside_id]
                )
        work.pointers = [p for p in work.pointers if (p.source_id, p.outside_id) in got]
        for n, ((source_id, thread_id), found) in enumerate(threads.items(), 1):
            before = await self.db.fetchall(
                "SELECT verdict, domain_id, project_id, summary FROM sort_results WHERE source_id=?"
                " AND thread_id=? ORDER BY sorted_at DESC, id DESC LIMIT 3",
                (source_id, thread_id),
            )
            messages = tuple(sorted((f[0] for f in found), key=lambda m: m.at))
            conv = Conversation(key="", messages=messages, source_id=source_id)
            work.conversations.append(
                Conversation(
                    key=f"c{n}",
                    messages=messages,
                    kind=found[0][1],
                    source_id=source_id,
                    where=found[0][2],
                    before=tuple(dict(r) for r in before),
                    sender_before=await learning.of_sender(self.db, source_id, check.sender(conv)),
                )
            )
        if not work.conversations:
            async with self.db.write() as c:
                if await _running(c, work.id):
                    await self.ports.queue.done(c, work.id)
                    await _end(c, work.id, "done", "nothing", now)
            return None
        limit = await self._number(EXAMPLES_KEY, EXAMPLES, 0, 50)
        corrections = await learning.corrections(self.db, work.conversations, limit)
        async with self.db.write() as c:
            if not await _running(c, work.id):
                return None
            return await self._batch(c, work, corrections)

    async def _batch(
        self, c: aiosqlite.Connection, work: _Work, corrections: tuple[dict[str, Any], ...] = ()
    ) -> Batch:
        domains = tuple(await self.ports.domains.tree(c))
        projects = tuple(await self.ports.projects.open_projects(c))
        # an answer that names what is gone by now would only be thrown away: a correction must not lead there
        there = {"domain_id": {d.id for d in domains}, "project_id": {p.id for p in projects}}
        corrections = tuple(
            {k: None if k in there and v not in there[k] else v for k, v in x.items()}
            for x in corrections
        )
        return Batch(
            conversations=tuple(work.conversations),
            domains=domains,
            projects=projects,
            categories=tuple(await self.ports.domains.categories(c)),
            corrections=corrections,
            rules=await _state(c, learning.RULES_KEY) or "",
        )

    # ---- what came of it -------------------------------------------------------------------------
    async def _finish(self, work: _Work, raw: list[dict[str, Any]], now: datetime) -> None:
        async with self.db.write() as c:
            if not await _running(c, work.id):
                return  # the lease ran out: another has these messages now
            mode = await self.mode(c)
            if mode == "off":
                await _release(c, work.id)
                await _end(c, work.id, "failed", "off", now)
                return
            on = {r["id"] for r in await _all(c, "SELECT id FROM sources WHERE state='on'")}
            for conv in [k for k in work.conversations if k.source_id not in on]:
                # disconnected meanwhile: nothing of it is stored
                for p in _pointers_of(work, conv):
                    await _release(c, work.id, (p.source_id, p.thread_id))
            batch = await self._batch(c, work)  # the lists as they are now
            results = check.check(raw, batch)
            made: dict[tuple[str | None, str], str] = {}  # new projects of this very batch
            stored = 0
            for conv in work.conversations:
                if conv.source_id not in on:
                    continue
                s = results[conv.key]
                named = (s.domain_id, s.new_name.casefold()) if s.new_name else None
                if named and named in made:
                    s = replace(s, project_id=made[named], new_name=None)
                thread = _pointers_of(work, conv)[0].thread_id
                if s.verdict == "unclear" and s.project_id is None:
                    # one more message he has to decide about belongs to the question that is already open
                    waiting = await self._waiting(c, conv.source_id, thread, batch.projects)
                    s = replace(s, project_id=waiting)
                landed, project = False, s.project_id
                if mode == "on" and s.verdict != "skip":
                    out = await self.ports.projects.land(c, s, now)
                    landed, project = True, out.project_id or s.project_id
                    if named and project:
                        made[named] = project
                if mode == "on":
                    await alerts.tell(c, self.sender, s, batch.categories, now)
                await _record(c, work.id, conv, thread, s, project, landed, now)
                stored += 1
            await self.ports.queue.done(c, work.id)
            await c.execute("UPDATE sort_batches SET results=? WHERE id=?", (stored, work.id))
            await _end(c, work.id, "done", "ok", now)
            await c.execute("DELETE FROM hub_state WHERE key=?", (DOWN_KEY,))
        log.info("sorter: %d conversations sorted (%s)", stored, mode)

    async def _waiting(
        self,
        c: aiosqlite.Connection,
        source_id: str,
        thread_id: str,
        projects: Sequence[ProjectChoice],
    ) -> str | None:
        """The project this conversation went to before, while that one still waits for him."""
        unclear = {p.id for p in projects if p.unclear}
        rows = await _all(
            c,
            "SELECT project_id FROM sort_results WHERE source_id=? AND thread_id=? AND landed=1"
            " ORDER BY sorted_at DESC, id DESC LIMIT 10",
            (source_id, thread_id),
        )
        return next((r["project_id"] for r in rows if r["project_id"] in unclear), None)

    async def _spent(self, batch_id: str, used: tuple[int, int] | None, seconds: float) -> None:
        """What the session cost, also when it failed: the trial shows what a day costs."""
        tokens_in, tokens_out = used or (None, None)
        async with self.db.write() as c:
            await c.execute(
                "UPDATE sort_batches SET tokens_in=?, tokens_out=?, seconds=? WHERE id=?",
                (tokens_in, tokens_out, round(seconds, 1), batch_id),
            )

    async def _down(self, work: _Work, e: SorterDown, now: datetime) -> None:
        log.warning("sorter: no answer (%s)", e.kind)
        counted = e.kind in ("crash", "timeout") and not e.systemic
        threads = [(p.source_id, p.thread_id) for p in work.pointers]
        tried = max((work.attempts.get(k, 0) for k in threads), default=0)
        if counted and len(work.conversations) == 1 and tried + 1 >= TRIES:
            if not await self._probe(work.account):
                counted = False  # it is not this conversation
            else:
                try:
                    await self._finish(work, [], now)  # no answer for it = unclear
                    return
                except Exception as failed:  # noqa: BLE001  it waits, like any other that failed
                    log.error("sorter: could not give up on a batch: %s", type(failed).__name__)
        async with self.db.write() as c:
            if not await _running(c, work.id):
                return
            if counted:
                wait = timedelta(seconds=CRASH_WAIT[min(tried, len(CRASH_WAIT) - 1)])
                await self.ports.queue.give_back(c, work.id, now + wait, e.kind)
            else:
                old = _loads(await _state(c, DOWN_KEY), {})
                n = old["n"] + 1 if old.get("kind") == e.kind else 0
                waits = DOWN_WAIT[e.kind]
                until = now + timedelta(seconds=waits[min(n, len(waits) - 1)])
                down = {"kind": e.kind, "n": n, "until": iso(until), "account": work.account}
                await _keep(c, DOWN_KEY, json.dumps(down), now)
                # the pause holds them all, and only for this account: no time on the rows themselves
                await _release(c, work.id, code=e.kind)
            await _end(c, work.id, "failed", e.kind, now)

    async def _probe(self, account: str) -> bool:
        conv = Conversation(key="c1", messages=(_Probe(),), source_id="probe")
        try:
            await self.make_sorter(account).sort(Batch(conversations=(conv,)))
        except Exception as e:  # noqa: BLE001
            log.warning("sorter: the test session failed too: %s", type(e).__name__)
            return False
        finally:
            await self._over()
        return True

    # ---- the one alert ---------------------------------------------------------------------------
    async def _watch(self, now: datetime) -> None:
        """One per outage: when the oldest waits longer than 2 h; armed again once nothing is that old."""
        no_account = await self.account() is None
        sending = await self.sender.mode() != "off"
        async with self.db.write() as c:
            if await self.mode(c) == "off":
                return
            oldest = await self.ports.queue.oldest_waiting(c)
            told = await _state(c, ALERT_KEY)
            if oldest is None or now - oldest <= LATE:
                if told:
                    await c.execute("DELETE FROM hub_state WHERE key=?", (ALERT_KEY,))
                return
            if told or not sending:
                return
            down = _loads(await _state(c, DOWN_KEY), {})
            why = _WHY_LATE.get("no_account" if no_account else down.get("kind", ""))
            text = "Sorting is behind: the oldest new message has waited over 2 hours."
            if why:
                text = f"{text} Reason: {why}."
            seen = store.Seen(kind="system", aliases=(ALERT_ALIAS,), seen_at=now)
            item_id = (await store.upsert(c, seen, now)).item_id
            assert item_id is not None  # the hub's own items are never purged
            at = attention.quiet_until(now) or now
            notice = Notice("alarm", iso(now), text, "now", False, at, at + plan.KEEP, bare=text)
            await self.sender.put(c, item_id, notice, now)
            await _keep(c, ALERT_KEY, iso(now), now)

    # ---- what ages out ---------------------------------------------------------------------------
    async def clean(self, now: datetime) -> None:
        """Once a night, also while sorting is off: what was stored does not stay for ever."""
        local = now.astimezone(ZoneInfo(self.cfg.tz))
        day = local.date() if local.time() >= NIGHT else local.date() - timedelta(days=1)
        if self._cleaned == day:
            return
        if (
            await clockguard.holds()
        ):  # what his corrections taught goes by age: a jumped clock keeps it
            return
        before = iso(now - timedelta(days=await self._number(KEEP_KEY, KEEP_DAYS, 1, 3650)))
        old = await self.db.fetchone(
            "SELECT 1 FROM sort_results WHERE sorted_at < ? UNION ALL SELECT 1 FROM sort_examples WHERE at < ?"
            " UNION ALL SELECT 1 FROM sort_batches WHERE started_at < ? AND state != 'running' LIMIT 1",
            (before, before, before),
        )
        if old is not None:
            async with self.db.write() as c:
                open_ids = json.dumps([p.id for p in await self.ports.projects.open_projects(c)])
                for table, at in (("sort_results", "sorted_at"), ("sort_examples", "at")):
                    await c.execute(
                        f"DELETE FROM {table} WHERE {at} < ? AND (project_id IS NULL"  # noqa: S608
                        " OR project_id NOT IN (SELECT value FROM json_each(?)))",
                        (before, open_ids),
                    )
                await c.execute(
                    "DELETE FROM sort_batches WHERE started_at < ? AND state != 'running'",
                    (before,),
                )
        self._cleaned = day

    # ---- his side --------------------------------------------------------------------------------
    async def learn(
        self,
        ctx: AuthContext,
        result_id: str,
        now: datetime,
        *,
        domain_id: str | None = None,
        project_id: str | None = None,
        owner: tuple[str, str] | None = None,  # (kind, id)
    ) -> str:
        """His correction: an example for the next sessions. Returns its id."""
        _only_him(ctx)
        async with self.db.write() as c:
            r = await _result(c, result_id)
            if domain_id is None and project_id is None and owner is None:
                raise HubError(422, "nothing to learn")
            if domain_id is not None and domain_id not in {
                d.id for d in await self.ports.domains.tree(c)
            }:
                raise HubError(422, "no such domain")
            if project_id is not None and project_id not in {
                p.id for p in await self.ports.projects.open_projects(c)
            }:  # fmt: skip
                raise HubError(422, "no such open project")
            if owner is not None and owner not in {
                (o.kind, o.id) for o in await self.ports.domains.choices(c)
            }:  # fmt: skip
                raise HubError(422, "no such owner")
            example_id = new_id()
            kind, who = owner or (None, None)
            if project_id is None and domain_id in (None, r["domain_id"]):
                project_id = r[
                    "project_id"
                ]  # not that of another domain: it belongs to the old one
            # his last word on one result is the one that counts, and pressing twice keeps one
            await c.execute("UPDATE sort_examples SET active=0 WHERE result_id=?", (result_id,))
            await c.execute(
                "INSERT INTO sort_examples(id, result_id, source_id, about, domain_id, project_id, owner_kind,"
                " owner_id, at) VALUES (?,?,?,?,?,?,?,?,?)",
                (example_id, result_id, r["source_id"], r["summary"], domain_id or r["domain_id"],
                 project_id, kind, who, iso(now)),
            )  # fmt: skip
            if (domain_id and domain_id != r["domain_id"]) or (
                project_id and project_id != r["project_id"]
            ):  # fmt: skip
                await c.execute(
                    "UPDATE sort_results SET mark='wrong', marked_at=? WHERE id=?",
                    (iso(now), result_id),
                )
            await audit(c, ctx.agent_id, "sorter.learn", result_id)
        return example_id

    async def bring_back(self, ctx: AuthContext, result_id: str, now: datetime) -> None:
        """A skipped one is for him to decide after all."""
        _only_him(ctx)
        async with self.db.write() as c:
            r = await _result(c, result_id)
            if r["verdict"] != "skip":
                raise HubError(409, "it was not skipped")
            project, landed = r["project_id"], False
            if await self.mode(c) == "on":
                ids = json.loads(r["outside_ids"])
                s = Sorted(
                    verdict="unclear",
                    domain_id=r["domain_id"],
                    project_id=None,
                    new_name=None,
                    summary=r["summary"],
                    why=r["why"],
                    sure=False,
                    categories=tuple(json.loads(r["categories"])),
                    aliases=tuple((r["source_id"], i) for i in ids),
                    sources=(r["source_id"],),
                    guesses=tuple(json.loads(r["guesses"])),
                    at=when(r["at"]) or now,
                )
                out = await self.ports.projects.land(c, s, now)
                project, landed = out.project_id, True
            await learning.keep(c, r, now)
            await c.execute(
                "UPDATE sort_results SET verdict='unclear', sure=0, project_id=?, landed=?, mark='wrong',"
                " marked_at=? WHERE id=?",
                (project, int(landed), iso(now), result_id),
            )
            await audit(c, ctx.agent_id, "sorter.bring_back", result_id)

    async def skipped_today(self, now: datetime) -> list[Skipped]:
        tz = ZoneInfo(self.cfg.tz)
        midnight = datetime.combine(now.astimezone(tz).date(), time(), tz).astimezone(UTC)
        rows = await self.db.fetchall(
            "SELECT * FROM sort_results WHERE sorted_at >= ? AND verdict='skip' ORDER BY sorted_at DESC, id DESC",
            (iso(midnight),),
        )
        return [
            Skipped(
                r["id"], r["source_id"], r["sender"], r["summary"], r["why"], when(r["at"]) or now
            )
            for r in rows
        ]


async def forget_source(c: aiosqlite.Connection, source_id: str) -> int:
    """ "Delete what was stored of a source": the results and corrections made of its messages. For part C:
    `hub.sources.service.on_forget(forget_source)`."""
    n = 0
    for table in ("sort_results", "sort_examples"):
        cur = await c.execute(f"DELETE FROM {table} WHERE source_id=?", (source_id,))  # noqa: S608
        n += cur.rowcount
    return n


async def loop(
    sorting: Sorting, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> None:
    while True:
        try:
            await sorting.turn(clock())
            alive.beat()
        except Exception as e:  # noqa: BLE001
            log.error("sorter: a turn failed: %s", type(e).__name__)
        await asyncio.sleep(TICK_S)


# ---- helpers ---------------------------------------------------------------------------------------
def _only_him(ctx: AuthContext) -> None:
    if ctx.agent_id != system_posts.OWNER or ctx.kind != "human":
        raise HubError(403, "only Ayman can do this")


def _loads(value: str | None, default: Any) -> Any:
    try:
        got = json.loads(value) if value else default
    except ValueError:
        return default
    return got if isinstance(got, type(default)) else default


def _pointers_of(work: _Work, conv: Conversation) -> list[Pointer]:
    ids = {m.outside_id for m in conv.messages}
    return [p for p in work.pointers if p.source_id == conv.source_id and p.outside_id in ids]


async def _one(c: aiosqlite.Connection, sql: str, args: Sequence[Any] = ()) -> aiosqlite.Row | None:
    async with c.execute(sql, args) as cur:
        return await cur.fetchone()


async def _all(c: aiosqlite.Connection, sql: str, args: Sequence[Any] = ()) -> list[aiosqlite.Row]:
    async with c.execute(sql, args) as cur:
        return list(await cur.fetchall())


async def _state(c: aiosqlite.Connection, key: str) -> str | None:
    row = await _one(c, "SELECT value FROM hub_state WHERE key=?", (key,))
    return row["value"] if row else None


async def _keep(c: aiosqlite.Connection, key: str, value: str, now: datetime) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'sorter')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at,"
        " updated_by=excluded.updated_by",
        (key, value, iso(now)),
    )


async def _running(c: aiosqlite.Connection, batch_id: str) -> bool:
    return (
        await _one(c, "SELECT 1 FROM sort_batches WHERE id=? AND state='running'", (batch_id,))
        is not None
    )


async def _end(
    c: aiosqlite.Connection, batch_id: str, state: str, code: str, now: datetime
) -> None:
    await c.execute(
        "UPDATE sort_batches SET state=?, result_code=?, ended_at=? WHERE id=?",
        (state, code, iso(now), batch_id),
    )


async def _release(
    c: aiosqlite.Connection,
    batch_id: str,
    conversation: tuple[str, str] | None = None,
    not_before: datetime | None = None,
    code: str | None = None,
) -> None:
    """Waits again, and it is no attempt against these messages (queue.give_back counts one)."""
    sql = (
        "UPDATE sort_queue SET state='waiting', batch_id=NULL, not_before=?, last_error=?"
        " WHERE batch_id=? AND state='taken'"
    )
    args: list[Any] = [iso(not_before) if not_before else None, code, batch_id]
    if conversation:
        sql += " AND source_id=? AND thread_id=?"
        args += conversation
    await c.execute(sql, args)


async def _result(c: aiosqlite.Connection, result_id: str) -> aiosqlite.Row:
    row = await _one(c, "SELECT * FROM sort_results WHERE id=?", (result_id,))
    if row is None:
        raise HubError(404, "no such result")
    return row


async def _record(
    c: aiosqlite.Connection,
    batch_id: str,
    conv: Conversation,
    thread_id: str,
    s: Sorted,
    project_id: str | None,
    landed: bool,
    now: datetime,
) -> None:
    await c.execute(
        "INSERT INTO sort_results(id, batch_id, source_id, thread_id, outside_ids, verdict, domain_id,"
        " project_id, new_project, summary, why, sure, guesses, categories, sender, landed, at, sorted_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (new_id(), batch_id, conv.source_id, thread_id, json.dumps([a[1] for a in s.aliases]), s.verdict,
         s.domain_id, project_id, s.new_name, s.summary[: prompt.SUMMARY_MAX], s.why[: prompt.WHY_MAX],
         int(s.sure), json.dumps(s.guesses), json.dumps(s.categories), check.sender(conv), int(landed),
         iso(s.at), iso(now)),
    )  # fmt: skip
