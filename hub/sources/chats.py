"""Which iMessage chats are read: his ticks (table `source_chats`). His session only. Audited with counts, never with a chat's
id or name: the id of a one-to-one chat holds the other one's number.

A tick stores the chat's id, its name and the moment: nothing older is ever read. It is a wish: the reader gives a chat only
after he ran allow-chats with sudo (hub/sources/imessage.py). Unticking is at once for the hub, which reads it no more, and
drops what of it still waits to be sorted; the reader's own list changes with the next allow-chats. Unticking the last one
disconnects."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from hub.auth.deps import AuthContext
from hub.collectors.config import Config
from hub.db.audit import audit
from hub.db.conn import Database
from hub.items.store import iso
from hub.rooms.errors import HubError
from hub.sources import imessage, service
from hub.sources.base import SourceError

SOURCE = "imessage"
MOST = 100  # chats that may be ticked
SHOWN = 100  # per group of the picker; search finds the rest


@dataclass(frozen=True)
class Row:
    chat: imessage.Chat
    chosen: bool
    waits: bool = False  # the reader's list says otherwise until he runs allow-chats


@dataclass(frozen=True)
class Picker:
    groups: list[Row]
    ones: list[Row]
    more_groups: int  # not shown
    more_ones: int
    chosen: int
    on: bool
    problem: str = ""  # our code when Messages cannot be read: then the lists hold only the ticked ones, by their stored name
    old: bool = False  # the reader works but is older than the hub expects
    to_add: int = 0  # ticked, and not on the reader's list yet
    to_remove: int = 0  # on the reader's list, and not ticked
    list_bad: bool = False  # the reader has no list that counts


async def _stored(db: Database) -> dict[str, str]:
    rows = await db.fetchall(
        "SELECT chat_id, name FROM source_chats WHERE source_id=? ORDER BY name", (SOURCE,)
    )
    return {r["chat_id"]: r["name"] for r in rows}


async def picker(
    db: Database, ctx: AuthContext, cfg: Config, now: datetime, query: str = ""
) -> Picker:
    """Asks the Messages reader: only when he asks for it."""
    service._him(ctx)  # noqa: SLF001
    ticked = await _stored(db)
    problem, old = "", False
    try:
        got = await imessage.listing(cfg.messages_reader)
        found, old = got.chats, got.old
    except SourceError as e:
        found, problem = [], e.code
    may: set[str] | None = None  # what the reader may read; None: it could not say
    list_bad = False
    if not problem:
        try:
            may = set(await imessage.allowed(cfg.messages_reader))
        except SourceError as e:
            list_bad = e.code == "no_allow"
            may = set() if list_bad else None
    adds = ticked.keys() - may if may is not None else set()
    removes = may - ticked.keys() if may is not None else set()
    code = problem or ("no_allow" if list_bad else imessage.code_of(old, bool(adds or removes)))
    async with db.write() as c:
        await imessage.note(c, code, now)
    row = await db.fetchone("SELECT state FROM sources WHERE id=?", (SOURCE,))
    known = {c.id for c in found}
    # a ticked one that is gone (or unreadable now) can still be unticked
    found += [imessage.Chat(i, name, True, 0, None) for i, name in ticked.items() if i not in known]
    want = query.casefold()
    if want:
        found = [c for c in found if want in c.name.casefold() or want in c.also.casefold()]
    split: list[list[Row]] = [[], []]
    over = [0, 0]
    for c in found:
        n = 0 if c.group else 1
        chosen = c.id in ticked
        if (
            chosen or c.id in removes or sum(not r.chosen for r in split[n]) < SHOWN
        ):  # a ticked one is always there
            split[n].append(Row(c, chosen, c.id in adds or c.id in removes))
        else:
            over[n] += 1
    return Picker(
        split[0], split[1], over[0], over[1], len(ticked), bool(row and row["state"] == "on"), problem, old,
        len(adds), len(removes), list_bad,
    )  # fmt: skip


async def choose(
    db: Database,
    ctx: AuthContext,
    cfg: Config,
    chat_id: str,
    on: bool,
    now: datetime,
) -> str:
    """ "ticked", "unticked" or "disconnected" (he unticked the last one of a connected source)."""
    service._him(ctx)  # noqa: SLF001
    did = await _choose(db, ctx, cfg, chat_id, on, now)
    await imessage.publish(db, cfg)  # for allow-chats
    return did


async def _choose(
    db: Database,
    ctx: AuthContext,
    cfg: Config,
    chat_id: str,
    on: bool,
    now: datetime,
) -> str:
    e = service.entry_of(SOURCE)
    found = None
    if on:  # the chat and its name from Messages itself, never from the form
        try:
            found = await imessage.chat(cfg.messages_reader, chat_id)
        except SourceError:
            raise HubError(409, "Messages cannot be read right now") from None
        if found is None:
            raise HubError(404, "that chat is not there")
    async with db.write() as c:
        async with c.execute("SELECT state FROM sources WHERE id=?", (SOURCE,)) as cur:
            row = await cur.fetchone()
        if found is not None:
            async with c.execute(
                "SELECT COUNT(*) FROM source_chats WHERE source_id=? AND chat_id != ?",
                (SOURCE, found.id),
            ) as cur:
                if ((await cur.fetchone()) or [0])[0] >= MOST:
                    raise HubError(409, f"at most {MOST} chats")
            if row is None:  # a row to hang the ticks on: connecting is its own press
                await service._upsert(c, e, "off", "{}", now)  # noqa: SLF001
            added = await c.execute(
                "INSERT INTO source_chats(source_id, chat_id, name, since) VALUES (?,?,?,?)"
                " ON CONFLICT(source_id, chat_id) DO NOTHING",
                (SOURCE, found.id, found.name, iso(now)),
            )
            if added.rowcount:
                await audit(c, ctx.agent_id, "board.chat_tick", SOURCE)
            return "ticked"
        gone = await c.execute(
            "DELETE FROM source_chats WHERE source_id=? AND chat_id=?", (SOURCE, chat_id)
        )
        if not gone.rowcount:
            return "unticked"
        cur = await c.execute(
            "UPDATE sort_queue SET state='dropped', last_error='unticked' WHERE source_id=? AND thread_id=?"
            " AND state IN ('waiting','taken')",
            (SOURCE, chat_id),
        )
        await audit(c, ctx.agent_id, "board.chat_untick", SOURCE, {"dropped": cur.rowcount})
        async with c.execute("SELECT 1 FROM source_chats WHERE source_id=?", (SOURCE,)) as cur:
            left = await cur.fetchone()
        if left is None and row is not None and row["state"] == "on":
            await service.off(c, ctx, e, now)
            return "disconnected"
    return "unticked"
