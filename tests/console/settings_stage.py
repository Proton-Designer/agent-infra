"""The Settings screen with real amounts of data, for a browser: the real hub on a free port, the real Messages reader and helper on a
made-up chat.db with hundreds of chats (long, odd and right-to-left names), a made-up Google, and sources that are connected, broken
and waiting. Used by test_settings_browser.py; it can be served by hand as well (`async with stage(tmp)`)."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from hub.agents import service
from hub.app import create_app
from hub.auth import scopes as sc
from hub.config import Settings
from hub.db.conn import Database
from hub.facts import service as facts
from hub.items.store import iso
from hub.sources.registry import keychain_item
from tests.collectors.conftest import FakeGoogle
from tests.sources.chatdb import ChatDB
from tests.sources.reader import Helper, Places, Reader, fresh

WORD = "correct horse battery"
ACCOUNTS = ("/Users/x/.claude", "/Users/x/.claude-b")
NASTY = "<img src=x onerror=alert(1)>\"'><script>x</script>"
ODD = (
    "Family",
    "100K MRR",
    "Tenure",
    "Wealth Nexus AI",
    "The Fam",
    "Senior Trip 2025",
    "~// DALLAS//~",
    "عائلة محمد 🌙",
    "חברים מהצבא",
    "🏀🏀🏀",
    NASTY,
    "A group whose name somebody made far too long so that it does not fit on one line of a laptop, and certainly not of a phone",
    "Donaudampfschifffahrtselektrizitätenhauptbetriebswerkbauunterbeamtengesellschaft",
)
GROUPS, ONES = 412, 188


@dataclass
class Stage:
    base: str
    db: Database
    owner: str
    app: Any
    places: Places
    reader: Reader
    helper: Helper
    google: dict[str, FakeGoogle]

    async def put(self, key: str, value: str) -> None:
        async with self.db.write() as c:
            await facts.put_state(c, key, value, datetime.now(UTC))

    async def source(self, sid: str, kind: str, account: str, collector: str, *, on: bool = True, alarm: bool = False) -> None:  # fmt: skip
        """A source as Connect (or Disconnect) leaves it, read a moment ago."""
        at = iso(datetime.now(UTC))
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO sources(id, kind, label, account, state, collector, options, connected_at, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,'{}',?,?,?)",
                (sid, kind, sid, account, "on" if on else "off", collector, at, at, at),
            )
            await c.execute(
                "INSERT INTO collectors(name, on_since, last_ok, alarm) VALUES (?,?,?,?)"
                " ON CONFLICT(name) DO UPDATE SET on_since=excluded.on_since, last_ok=excluded.last_ok, alarm=excluded.alarm",
                (collector, at, at, int(alarm)),
            )

    async def wait_for_sorting(self, sid: str, n: int) -> None:
        at = iso(datetime.now(UTC))
        async with self.db.write() as c:
            for i in range(n):
                await c.execute(
                    "INSERT INTO sort_queue(source_id, outside_id, thread_id, arrived_at, queued_at) VALUES (?,?,?,?,?)",
                    (sid, f"{sid}-{i}", f"t{i}", at, at),
                )

    async def mixed(self) -> None:
        """One of each: connected, sign-in gone, not working, never connected."""
        self.google[""].token = {"gmail": "g1", "calendar": "c1"}
        self.google[keychain_item("drive", "personal")].token = {"drive": "d1"}
        await self.source("gmail-personal", "gmail", "personal", "mail")
        await self.wait_for_sorting("gmail-personal", 4)
        await self.source("gmail-business", "gmail", "business", "gmail:gmail-business")
        await self.source("drive", "drive", "personal", "drive:drive", alarm=True)

    async def allowed(self) -> set[str]:
        return {x.partition(" ")[2] for x in self.places.allowed.read_text().splitlines()}

    async def ticked(self) -> set[str]:
        return {r["name"] for r in await self.db.fetchall("SELECT name FROM source_chats")}

    async def choose(self, *names: str) -> None:
        """Ticks saved earlier, the way the page does it."""
        ids = [i for i, n in chats() if n in names]
        async with httpx.AsyncClient(base_url=self.base) as c:
            await c.post("/dashboard/login", data={"token": self.owner})
            r = await c.post(
                "/dashboard/board-settings/chats-save",
                data={"shown": ids, "on": ids, "password": WORD},
                headers={"HX-Request": "true"},
            )
            assert "Added: " in r.text, re.findall(r'data-qa="board-said".*?</p>', r.text)


def chats() -> list[tuple[str, str]]:
    """(id, name) of every made-up group chat; "" = Messages has no name for it."""
    names = [*ODD, *("" if n % 3 == 0 else f"Group {n}" for n in range(GROUPS - len(ODD)))]
    return [(f"iMessage;+;chat{n}", name) for n, name in enumerate(names)]


def fill(db: ChatDB) -> None:
    now = datetime.now(UTC)
    db.con.execute("BEGIN")
    for n, (chat_id, name) in enumerate(chats()):
        members = [f"+1555{(n * 37 + k * 991) % 10_000_000:07d}" for k in range(2 + n % 14)]
        db.chat(chat_id, *members, name=name, group=True)
        db.say(chat_id, now - timedelta(hours=1 + n * 9), "hello", sender=members[0])
    for n in range(ONES):
        who = f"person{n}@example.test" if n % 5 == 0 else f"+1555{(n * 7919) % 10_000_000:07d}"
        chat_id = db.chat(f"iMessage;-;{who}", who)
        db.say(chat_id, now - timedelta(hours=2 + n * 20), "hello", sender=who)
    db.con.execute("COMMIT")


@contextlib.asynccontextmanager
async def stage(tmp: Path, *, board: str = "on") -> AsyncIterator[Stage]:
    places = fresh()
    places.set_password(WORD)
    places.allow()
    fill(ChatDB(places.db))
    reader, helper = Reader(places), Helper(places)
    app = create_app(Settings(db_path=str(tmp / "stage.db"), reaper_interval_s=0))
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
            if task.done():
                task.result()
        db: Database = app.state.db
        owner = await service.create_permanent(
            db, None, id="ayman", kind="human", tier="owner", scopes=sorted(sc.ALL_SCOPES), allow_owner=True,
        )  # fmt: skip
        now = datetime.now(UTC)
        google = {
            "": FakeGoogle(now),
            keychain_item("gmail", "business"): FakeGoogle(now),
            keychain_item("drive", "personal"): FakeGoogle(now),
        }
        for g in google.values():
            g.token = {}
        b = app.state.board
        b.accounts._present = lambda: google[""]  # noqa: SLF001
        b.accounts._other = lambda _which, item: google[item]  # noqa: SLF001
        b.accounts._made.clear()  # noqa: SLF001
        b.collect = replace(
            b.collect, sorter_accounts=ACCOUNTS, messages_reader=str(places.folder), messages_wish=str(places.wish),
        )  # fmt: skip
        port = server.servers[0].sockets[0].getsockname()[1]
        s = Stage(f"http://127.0.0.1:{port}", db, owner.token, app, places, reader, helper, google)
        await s.put("board_mode", board)
        yield s
    finally:
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, 10)
        helper.stop()
        reader.stop()
