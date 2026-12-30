"""What Ayman does with his sources: see them, connect, disconnect, forget what was stored. His session only. Every change is
audited with ids and counts, never with words.

Connect never signs in: that is his own step on the Mini (scripts/board_connect_google.py). Disconnect stops the reading in
the same transaction that says so; a pass under way writes nothing after it (hub/sources/hand.py). Forget takes the source's
pointers, ticked chats and whatever other parts hold of it (`on_forget`). What the board itself shows (items) stays."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import aiosqlite

from hub.auth.deps import AuthContext
from hub.collectors import config
from hub.collectors.config import Config
from hub.db.audit import audit
from hub.db.conn import Database
from hub.items import store
from hub.items.store import iso
from hub.rooms.errors import HubError
from hub.sources import hand as handing
from hub.sources.registry import BY_ID, CATALOGUE, Accounts, Entry
from hub.trust import service as trust

# other parts register what they hold of a source: `async (c, source_id) -> rows deleted`
FORGET: list[Callable[[aiosqlite.Connection, str], Awaitable[int]]] = []


def on_forget(hook: Callable[[aiosqlite.Connection, str], Awaitable[int]]) -> None:
    if hook not in FORGET:
        FORGET.append(hook)


@dataclass(frozen=True)
class Seen:
    """One row of Settings."""

    entry: Entry
    state: str  # on | off | "" (never connected or disconnected)
    signed_in: bool
    last_ok: str | None
    alarm: bool
    waiting: int  # pointers not yet sorted
    stored: int  # everything `forget` would take from the queue and the chats
    read_by_part: bool  # never connected, but the Mail or Calendar part reads it
    part: bool = False  # the Mail or Calendar part is on and reads this one, connected or not


def _him(ctx: AuthContext) -> None:
    if not trust.is_owner(ctx):
        raise HubError(403, "only Ayman's session")


def entry_of(source_id: str) -> Entry:
    entry = BY_ID.get(source_id)
    if entry is None or not entry.kind:
        raise HubError(404, "no such source")
    return entry


async def sources(db: Database, ctx: AuthContext, accounts: Accounts, cfg: Config) -> list[Seen]:
    _him(ctx)
    rows = {r["id"]: r for r in await db.fetchall("SELECT * FROM sources")}
    runs = {r["name"]: r for r in await db.fetchall("SELECT * FROM collectors")}
    counts = {
        r["source_id"]: (r["waiting"], r["total"])
        for r in await db.fetchall(
            "SELECT source_id, SUM(state IN ('waiting','taken')) AS waiting, COUNT(*) AS total"
            " FROM sort_queue GROUP BY source_id"
        )
    }
    chosen = {
        r["source_id"]: r["n"]
        for r in await db.fetchall(
            "SELECT source_id, COUNT(*) AS n FROM source_chats GROUP BY source_id"
        )
    }
    modes = {
        "gmail": await config.mode(db, config.GMAIL_MODE_KEY, cfg.gmail_mode),
        "calendar": await config.mode(db, config.CALENDAR_MODE_KEY, cfg.calendar_mode),
    }
    out = []
    for e in CATALOGUE:
        row, run = rows.get(e.id), runs.get(e.collector) if e.kind else None
        signed = e.kind == "imessage"  # nothing to sign in to
        if e.kind and not e.needs and not signed:
            signed = await accounts.of(e.kind, e.account).signed_in(e.kind)  # pyright: ignore[reportArgumentType]
        waiting, total = counts.get(e.id, (0, 0))
        total += chosen.get(e.id, 0)
        present = e.collector in ("mail", "calendar") if e.kind else False
        out.append(
            Seen(
                e,
                row["state"] if row else "",
                signed,
                run["last_ok"] if run and run["on_since"] else None,
                bool(run and run["alarm"]),
                waiting,
                total,
                row is None and present and modes[e.kind] != "off",
                present and modes[e.kind] != "off",
            )
        )
    return out


async def _upsert(
    c: aiosqlite.Connection, e: Entry, state: str, options: str, now: datetime
) -> None:
    at = iso(now)
    await c.execute(
        "INSERT INTO sources(id, kind, label, account, state, collector, options, connected_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state, options=excluded.options,"
        " connected_at=excluded.connected_at, updated_at=excluded.updated_at",
        (e.id, e.kind, e.label, e.account, state, e.collector, options, at if state == "on" else None, at, at),
    )  # fmt: skip


class Stale(HubError):
    """Something was pressed on this source after the sign-in panel was drawn."""

    def __init__(self) -> None:
        super().__init__(409, "it was changed meanwhile, press Connect again")


async def drawn(db: Database, source_id: str) -> str:
    """How the source stands, for a sign-in panel: `connect` takes the panel's word only while it still stands so."""
    row = await db.fetchone("SELECT state, updated_at FROM sources WHERE id=?", (source_id,))
    return f"{row['state']}|{row['updated_at']}" if row else ""


async def connect(
    db: Database,
    ctx: AuthContext,
    source_id: str,
    accounts: Accounts,
    now: datetime,
    *,
    panel: str | None = None,  # `drawn` when the waiting panel was made; None = he pressed Connect
) -> bool:
    """False: there is no sign-in for it yet, and nothing changed. Raises Stale for a panel left open over a Disconnect."""
    _him(ctx)
    e = entry_of(source_id)
    if e.needs:
        raise HubError(409, f"{e.label}: {e.needs.lower()}")
    if panel is not None and panel != await drawn(db, e.id):
        raise Stale
    if e.kind != "imessage" and not await accounts.of(e.kind, e.account).signed_in(e.kind):  # pyright: ignore[reportArgumentType]
        return False
    async with db.write() as c:
        if e.kind == "imessage":
            async with c.execute("SELECT 1 FROM source_chats WHERE source_id=?", (e.id,)) as cur:
                if await cur.fetchone() is None:
                    raise HubError(409, "choose at least one chat first")
        async with c.execute("SELECT state, updated_at FROM sources WHERE id=?", (e.id,)) as cur:
            row = await cur.fetchone()
        if panel is not None and panel != (f"{row['state']}|{row['updated_at']}" if row else ""):
            raise Stale
        if row is None or row["state"] != "on":
            await _upsert(c, e, "on", json.dumps({"since": iso(now)}), now)
            await audit(c, ctx.agent_id, "board.source_connect", e.id)
    return True


async def disconnect(db: Database, ctx: AuthContext, source_id: str, now: datetime) -> None:
    _him(ctx)
    e = entry_of(source_id)
    async with db.write() as c:
        await off(c, ctx, e, now)


async def off(c: aiosqlite.Connection, ctx: AuthContext, e: Entry, now: datetime) -> None:
    """Inside the caller's write transaction."""
    await _upsert(c, e, "off", "{}", now)
    await store.collector_off(c, e.collector)
    # connected again it starts at that moment: what came meanwhile is not read
    await c.execute("UPDATE collectors SET cursor=NULL, last_ok=NULL WHERE name=?", (e.collector,))
    await audit(c, ctx.agent_id, "board.source_disconnect", e.id)


async def forget(db: Database, ctx: AuthContext, source_id: str) -> int:
    """How many stored things are gone. Only of a source that is not connected."""
    _him(ctx)
    e = entry_of(source_id)
    async with db.write() as c:
        row = await handing.row_of(db, e.collector)
        if row is not None and row["state"] == "on":
            raise HubError(409, "disconnect it first")
        n = 0
        for sql in (
            "DELETE FROM sort_queue WHERE source_id=?",
            "DELETE FROM source_chats WHERE source_id=?",
            "DELETE FROM source_private WHERE source_id=?",
        ):
            n += (await c.execute(sql, (e.id,))).rowcount
        for hook in FORGET:
            n += await hook(c, e.id)
        await audit(c, ctx.agent_id, "board.source_forget", e.id, {"rows": n})
    return n
