"""The whole hub on a made-up clock: `create_app` with every part of hub/board.py, a made-up Google, a phone, agents with real
tokens, and the hub's REAL wake dispatcher beside the board, because both can make his phone ring.

`House.run` calls the parts in the order the hub does. Times are of the made-up clock everywhere the board looks; what the rest of
the hub stamps by itself (message rows) is set to that clock right after."""

from __future__ import annotations

import json
import shutil
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from hub import app as app_module
from hub import board as board_module
from hub.agents import service as agents_service
from hub.app import create_app
from hub.auth import scopes as sc
from hub.board import Board
from hub.collectors.loop import Collectors
from hub.config import Settings
from hub.db.conn import Database
from hub.db.migrate import migrate
from hub.delivery.wake import WakeDispatcher, WakePolicy
from hub.facts import api as facts_api
from hub.facts import watch
from hub.items.store import iso
from hub.messages import attention
from hub.owners import api as owners_api
from hub.rules import tick as rules_tick
from hub.trust import service as trust
from tests.collectors.conftest import FakeGoogle, event, mail, move
from tests.items.conftest import QUIET_ID, TZ, Crash, FakePush, local

__all__ = ["QUIET_ID", "TZ", "event", "local", "mail", "move"]

SEC, MIN, H = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
STEP, IDLE = 30 * SEC, 5 * MIN
OWNER = "ayman"
WORD = "ZEBRAQUARTZ"  # stands in what comes from outside
NTFY = "https://ntfy.example.com/hub"
PARTS = ("facts", "items_sender", "owners", "collect_gmail", "collect_calendar")
NEW_TABLES = (
    "facts", "fact_subjects", "fact_aliases", "fact_history", "fact_years", "fact_questions", "fact_changes",
    "fact_forgotten", "fact_cards", "fact_card_sent", "items", "item_aliases", "item_changes", "item_outbox",
    "item_tombstones", "collectors", "item_routes", "item_turns", "item_actions", "item_outages", "outside_marks",
    "owner_taps",
)  # fmt: skip


@dataclass
class Agent:
    """What a simulated agent does with an item it is given: accept, maybe mail the client, finish."""

    id: str
    token: str
    up: bool = True
    sessions: int = 1
    sends: bool = False
    dies_after_send: bool = False
    works: timedelta = 2 * MIN
    refuses: bool = False
    held: dict[tuple[str, int], tuple[str, datetime]] = field(default_factory=dict)


@dataclass
class House:
    app: Any
    db: Database
    client: httpx.AsyncClient
    google: FakeGoogle
    push: FakePush
    now: datetime
    tokens: dict[str, str]
    agents: dict[str, Agent] = field(default_factory=dict)
    rings: list[datetime] = field(default_factory=list)  # by the wake dispatcher
    mailed: list[tuple[str, str]] = field(default_factory=list)  # what agents sent to the world
    mini: bool = True
    answers: bool = True  # he presses "got it" on what is critical
    looks: int = 0

    def __post_init__(self) -> None:
        self.dispatched = 0
        self.restart()

    # ---- the process ---------------------------------------------------------------------------
    def restart(self) -> None:
        """All there is to remember is in the database."""
        s, state = self.app.state.settings, self.app.state
        self.board: Board = board_module.build(
            s, self.db, state.notifier, state.wake_policy, push=self.push, google=lambda: self.google
        )  # fmt: skip
        state.board, state.facts, state.owners = self.board, self.board.facts, self.board.owners
        self.collectors = Collectors(
            self.db, self.board.sender, self.board.google, self.board.collect
        )
        self.wake = WakeDispatcher(
            self.db,
            state.notifier,
            default_tz=TZ,
            http=httpx.AsyncClient(transport=httpx.MockTransport(self._ntfy)),
            clock=lambda: self.now,
            policy=WakePolicy.from_lists(["ntfy.example.com"], []),
            resolver=self._resolve,
        )

    async def _resolve(self, _host: str) -> list[str]:
        return ["93.184.216.34"]

    def _ntfy(self, _req: httpx.Request) -> httpx.Response:
        self.rings.append(self.now)
        return httpx.Response(200)

    async def step(self) -> None:
        self.push.advance(self.now)
        self.google.now = self.now
        if not self.mini:
            return
        try:
            await trust.sweep(self.db, self.now)
            await watch.sweep(self.db, self.now, self.board.facts)
            await self.collectors.turn(self.now)
            await self.board.turn(self.now)
            await self.board.sender.tick(self.now)
        except Crash:
            self.restart()
        await self.dispatch()
        await self.work()
        if self.answers and self.push.phone:
            for r in await self.db.fetchall(
                "SELECT DISTINCT item_id FROM item_outbox WHERE state='sent' AND critical=1 AND ack IS NULL"
            ):
                await self.board.sender.ack(r["item_id"], "got_it", self.now)

    async def dispatch(self) -> None:
        for r in await self.db.fetchall(
            "SELECT seq FROM messages WHERE seq > ? ORDER BY seq", (self.dispatched,)
        ):
            self.dispatched = r["seq"]
            await self.wake.on_message(r["seq"])
        await self.wake.tick()

    async def run(self, until: datetime, step: timedelta = STEP) -> None:
        while self.now < until:
            await self.step()
            self.now = min(self.now + step, until)
        self.push.advance(self.now)

    async def nap(self, until: datetime) -> None:
        """A long quiet time: every full 5 min, as often as the sender needs to know that it did not sleep."""
        off = (self.now - datetime(2027, 1, 1, tzinfo=UTC)) % IDLE
        if off:
            await self.run(min(until, self.now - off + IDLE), IDLE)
        await self.run(until, IDLE)

    # ---- the agents ----------------------------------------------------------------------------
    def h(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"}

    async def call(self, who: str, method: str, path: str, **body: Any) -> httpx.Response:
        return await self.client.request(method, path, headers=self.h(who), json=body or None)

    async def work(self) -> None:
        """What each agent that is up does with its turns, over HTTP with its own token."""
        live = await self.db.fetchall(
            "SELECT DISTINCT agent_id FROM item_turns WHERE ended_at IS NULL"
        )
        for a in [self.agents[r["agent_id"]] for r in live if r["agent_id"] in self.agents]:
            if not a.up:
                continue
            for it in (await self.call(a.id, "GET", "/v1/items/mine")).json()["items"]:
                key = (it["item_id"], it["turn"])
                base = f"/v1/items/{key[0]}"
                if a.refuses:
                    await self.call(a.id, "POST", f"{base}/refuse", turn=key[1])
                    continue
                if not it["accepted"]:
                    self.looks += 1
                    for _ in range(a.sessions):  # each session of the same agent tries
                        got = await self.call(a.id, "POST", f"{base}/accept", turn=key[1])
                        token = got.json()["token"] if got.status_code == 200 else "no-token"
                        a.held.setdefault(key, (token, self.now))
                        if a.sends:
                            said = await self.call(
                                a.id, "POST", f"{base}/claim", turn=key[1], token=token,
                                act="send_mail", target="client@bluekite.example",
                            )  # fmt: skip
                            if said.status_code == 200 and said.json()["granted"]:
                                self.mailed.append((a.id, key[0]))
                                a.up = not a.dies_after_send
                elif key in a.held and self.now - a.held[key][1] >= a.works:
                    token = a.held.pop(key)[0]
                    await self.call(a.id, "POST", f"{base}/finish", turn=key[1], token=token, outcome="done, he can read it")  # fmt: skip

    async def say(self, who: str, body: str, room: str | None = None, **more: Any) -> str:
        """A message through the hub's own door; `room` None = a DM to the first agent (his) or to him."""
        to = "bravo" if who != "bravo" else "alpha"
        path = f"/v1/rooms/{room}/messages" if room else f"/v1/dm/{to}/messages"
        r = await self.call(who, "POST", path, body=body, **more)
        assert r.status_code == 201, r.text
        mid = r.json()["id"]
        async with self.db.write() as c:
            await c.execute("UPDATE messages SET created_at=? WHERE id=?", (iso(self.now), mid))
        return mid

    # ---- the world -----------------------------------------------------------------------------
    @property
    def events(self) -> list[dict[str, Any]]:
        return self.google.calendars["primary"]

    async def state(self, key: str, value: Any) -> None:
        text = value if isinstance(value, str) else json.dumps(value)
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,'','test')"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, text),
            )

    # ---- what came of it -----------------------------------------------------------------------
    def told(self, since: datetime | None = None) -> list[tuple[datetime, str]]:
        """Everything his phone showed but the quiet push."""
        return [
            (at, text)
            for at, pid, text in self.push.phone
            if pid != QUIET_ID and (since is None or at >= since)
        ]

    def quiet(self) -> list[datetime]:
        return [at for at, pid, _ in self.push.phone if pid == QUIET_ID]

    async def items(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM items WHERE kind != 'system' ORDER BY created_at, id"
        )
        return [dict(r) for r in rows]

    async def queue(self, more: str = "1=1") -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in await self.db.fetchall(f"SELECT * FROM item_outbox WHERE {more} ORDER BY id")
        ]

    async def dm(self) -> list[str]:
        """The hub's lines in his system DM."""
        return [
            r["body"]
            for r in await self.db.fetchall(
                "SELECT body FROM messages WHERE room_id='dm:ayman:system' ORDER BY seq"
            )
        ]

    async def to_agents(self) -> list[str]:
        """Every line of the hub to an agent, body and data."""
        return [
            f"{r['body']} {r['data']}"
            for r in await self.db.fetchall(
                "SELECT body, data FROM messages WHERE sender_id='system' AND room_id LIKE 'dm:%'"
                " AND room_id != 'dm:ayman:system' ORDER BY seq"
            )
        ]

    async def turns(self) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in await self.db.fetchall("SELECT * FROM item_turns ORDER BY given_at, turn")
        ]

    async def count(self, table: str) -> int:
        row = await self.db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
        assert row is not None
        return row["n"]


async def _blank(path: Path) -> None:
    """A migrated database, once per test session: copying it is much faster than 74 migrations."""
    db = await Database.open(str(path))
    await migrate(db)
    await db.close()


async def _never(*_a: Any, **_kw: Any) -> None:
    """Stands for a loop of the hub that this house does not run."""


@asynccontextmanager
async def open_house(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    *,
    mode: str = "on",
    blank: Path | None = None,
    **settings: Any,
) -> AsyncIterator[House]:
    for name in (
        "ON",
        "BUDGET",
        "QUIET",
        "TZ",
        "PER_SOURCE",
    ):  # create_app sets them: put back after
        monkeypatch.setattr(attention, name, getattr(attention, name))
    # The hub's own minute loops go by the wall clock and write: a test that ran over a full minute saw their write among its own
    for module, loop in ((rules_tick, "loop"), (app_module, "teams_sweep_loop")):
        monkeypatch.setattr(module, loop, _never)
    path = folder / "hub.db"
    if blank is not None:
        shutil.copy(blank, path)
    cfg = Settings(
        **{
            "db_path": str(path),
            "reaper_interval_s": 0,
            "wake_enabled": False,  # the harness drives the dispatcher itself
            "librarian_check_interval_s": 0,
            "attention": True,
            "attention_tz": TZ,
            "wake_timezone": TZ,
            "heartbeat_alerts": str(folder / "none"),
            "email_ring_from": "hub@example.test",
            **dict.fromkeys(PARTS, mode),
            **settings,
        }
    )
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        db: Database = app.state.db
        tokens = {}
        him = await agents_service.create_permanent(
            db, None, id=OWNER, kind="human", tier="owner", scopes=sorted(sc.ALL_SCOPES), allow_owner=True
        )  # fmt: skip
        tokens[OWNER] = him.token
        for name in ("alpha", "bravo", "charlie", "lead"):
            made = await agents_service.create_permanent(
                db, OWNER, id=name, kind="claude_code", tier="local", scopes=sorted(sc.TIER_MAX_SCOPES["local"])
            )  # fmt: skip
            tokens[name] = made.token
        async with db.write() as c:
            await c.execute(
                "UPDATE agents SET wake=? WHERE id=?",
                (json.dumps({"type": "ntfy", "target": {"url": NTFY}, "min_interval_s": 60}), OWNER),
            )  # fmt: skip
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            house = House(app, db, client, FakeGoogle(now), FakePush(now), now, tokens)
            house.agents = {n: Agent(n, tokens[n]) for n in ("alpha", "bravo", "charlie")}
            for api in (owners_api, facts_api):
                monkeypatch.setattr(api, "_now", lambda: house.now)
            await house.state("trust_mode", mode)
            await house.dispatch()
            house.rings.clear()
            yield house


@pytest.fixture(scope="session")
def blank(tmp_path_factory) -> Path:
    import asyncio

    path = tmp_path_factory.mktemp("board") / "blank.db"
    asyncio.run(_blank(path))
    return path


@pytest.fixture
def open_at(tmp_path, monkeypatch, blank) -> Callable[..., Any]:
    """`async with open_at(local(10), titles=...) as h`"""

    def make(now: datetime, **more: Any) -> Any:
        return open_house(tmp_path, monkeypatch, now, blank=blank, **more)

    return make


async def routes(h: House, *who: str, area: str = "*") -> None:
    r = await h.call(
        OWNER, "PUT", f"/v1/items/routes/{area}",
        routes=[{"agent_id": a, "can": ["mail", "calendar"]} for a in who],
    )  # fmt: skip
    assert r.status_code == 200, r.text


@pytest.fixture
async def h(open_at) -> AsyncIterator[House]:
    """10:00 on a winter Wednesday, everything on, one quiet first turn behind it."""
    async with open_at(local(10), items_push_titles=True) as house:
        await house.state("collect_named_people", ["bluekite.example", "harborair.example"])
        await house.run(local(10, 1))
        yield house
