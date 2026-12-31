"""Which iMessage chats are read: his ticks (table `source_chats`). His session only. Audited with counts, never with a chat's
id or name: the id of a one-to-one chat holds the other one's number.

He ticks, presses Save and, when a chat is added, types the Messages password: chats-helper, a program of root's, checks it and
writes the reader's list (hub/sources/chats_helper.py). Only then does the hub store its own ticks, with the moment: nothing
older is ever read. Unticking drops what of a chat still waits to be sorted; unticking the last one disconnects."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from hub.auth.deps import AuthContext
from hub.collectors.config import Config
from hub.db.audit import audit
from hub.db.conn import Database
from hub.items.store import iso
from hub.rooms.errors import HubError
from hub.sources import chats_helper as helper
from hub.sources import imessage, service
from hub.sources.base import SourceError

SOURCE = "imessage"
MOST = 100  # chats that may be ticked
SHOWN = 1000  # per group of the picker, which filters them as he types; search finds the rest


@dataclass(frozen=True)
class Row:
    chat: imessage.Chat
    chosen: bool
    waits: bool = False  # the reader's list says otherwise until the next Save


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
    helper: bool = True  # chats-helper answers, so Save can work
    carried: tuple[
        tuple[str, bool], ...
    ] = ()  # changes not saved yet, of chats the search does not show


async def _stored(db: Database) -> dict[str, str]:
    rows = await db.fetchall(
        "SELECT chat_id, name FROM source_chats WHERE source_id=? ORDER BY name", (SOURCE,)
    )
    return {r["chat_id"]: r["name"] for r in rows}


async def picker(
    db: Database,
    ctx: AuthContext,
    cfg: Config,
    now: datetime,
    query: str = "",
    pressed: tuple[set[str], set[str]]
    | None = None,  # (shown, ticked there) of a panel not saved yet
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
    boxes = set(ticked) if pressed is None else wanted(set(ticked), *pressed)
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
        chosen = c.id in boxes
        # a ticked one is always there, and so is one whose box was changed
        if (
            chosen
            or c.id in ticked
            or c.id in removes
            or sum(not r.chosen for r in split[n]) < SHOWN
        ):
            split[n].append(Row(c, chosen, c.id in adds or c.id in removes))
        else:
            over[n] += 1
    visible = {r.chat.id for rows in split for r in rows}
    carried = tuple((i, i in boxes) for i in sorted((boxes ^ set(ticked)) - visible))
    return Picker(
        split[0], split[1], over[0], over[1], len(ticked), bool(row and row["state"] == "on"), problem, old,
        len(adds), len(removes), list_bad, await helper.ping(cfg.messages_reader), carried,
    )  # fmt: skip


_REFUSED = {
    "password": "type the Messages password: a chat is added only with it",
    "wrong": "that is not the Messages password",
    "unset": "no Messages password is set: run the install command on the Mac Mini",
    "short": f"the new password needs {helper.PASSWORD_MIN} to {helper.PASSWORD_MAX} characters",
    "missing": "the helper on the Mac Mini does not answer",
    "slow": "the helper on the Mac Mini did not answer in time: look at the list before you press again",
    "rubbish": "the helper on the Mac Mini answered something else than it should",
    "reader": "the Messages reader could not be asked",
    "list": "the reader's list or its folder is not as it must be: install again",
    "changed": "the list changed meanwhile, press Save again",
    "write": "the list could not be written",
    "bad": "that could not be passed on",
}


def _refused(e: helper.HelperError) -> HubError:
    if e.code == "wait":
        return HubError(429, f"too many wrong passwords: try again in {e.wait} seconds")
    words = _REFUSED[e.code]
    if e.code == "wrong" and e.wait:
        words += f" (the next try has to wait {e.wait} seconds)"
    return HubError(409, words)


def wanted(ticked: set[str], shown: set[str], on: set[str]) -> set[str]:
    """What the press asks for: the ticks of chats it did not show stay."""
    return (ticked - shown) | on


async def save(
    db: Database,
    ctx: AuthContext,
    cfg: Config,
    shown: set[str],
    on: set[str],
    password: str,
    now: datetime,
) -> str:
    """One press on Save: the reader's list first, through the helper, then the hub's ticks. Says by name what came and went."""
    service._him(ctx)  # noqa: SLF001
    ticked = await _stored(db)
    want = wanted(set(ticked), shown, on)
    if len(want) > MOST:
        raise HubError(409, f"at most {MOST} chats")
    try:
        found = {c.id: c for c in await imessage.chats(cfg.messages_reader)}
    except SourceError:
        if want - set(
            ticked
        ):  # without the names nothing new is ticked: the list is left alone too
            raise _refused(helper.HelperError("reader")) from None
        found = {}
    if any(len(i.encode("utf-8", "replace")) > imessage.MAX_ID for i in want):
        raise HubError(404, "that chat is not there")
    try:
        did = await helper.set_list(cfg.messages_reader, password, sorted(want))
    except helper.HelperError as e:
        raise _refused(e) from None
    want -= set(did.unknown)
    e = service.entry_of(SOURCE)
    new = [i for i in want - set(ticked) if i in found]
    gone = set(ticked) - want
    names = {**ticked, **{i: c.name for i, c in found.items()}}
    added = set(new) | set(did.added)
    removed = gone | set(did.removed)
    async with db.write() as c:
        async with c.execute("SELECT state FROM sources WHERE id=?", (SOURCE,)) as cur:
            row = await cur.fetchone()
        if new and row is None:  # a row to hang the ticks on
            await service._upsert(c, e, "off", "{}", now)  # noqa: SLF001
        for chat_id in new:
            await c.execute(
                "INSERT INTO source_chats(source_id, chat_id, name, since) VALUES (?,?,?,?)"
                " ON CONFLICT(source_id, chat_id) DO NOTHING",
                (SOURCE, chat_id, found[chat_id].name, iso(now)),
            )
        dropped = 0
        for chat_id in gone:
            await c.execute(
                "DELETE FROM source_chats WHERE source_id=? AND chat_id=?", (SOURCE, chat_id)
            )
            cur = await c.execute(
                "UPDATE sort_queue SET state='dropped', last_error='unticked' WHERE source_id=? AND thread_id=?"
                " AND state IN ('waiting','taken')",
                (SOURCE, chat_id),
            )
            dropped += cur.rowcount
        await audit(
            c, ctx.agent_id, "board.chat_save", SOURCE,
            {"added": len(added), "removed": len(removed), "dropped": dropped},
        )  # fmt: skip
        async with c.execute("SELECT 1 FROM source_chats WHERE source_id=?", (SOURCE,)) as cur:
            left = await cur.fetchone()
        on_now = bool(row and row["state"] == "on")
        if left is None and on_now:
            await service.off(c, ctx, e, now)
        # only after the password was checked (the helper added a chat) does Save itself connect
        if left is not None and did.added and not on_now:
            await service._upsert(c, e, "on", json.dumps({"since": iso(now)}), now)  # noqa: SLF001
            await audit(c, ctx.agent_id, "board.source_connect", SOURCE)
    await imessage.publish(db, cfg)  # so that allow-chats, the fallback, knows the same

    def said(ids: set[str]) -> str:
        return ", ".join(sorted(f"“{names.get(i) or 'a chat without a name'}”" for i in ids))

    parts = [
        f"Added: {said(added)}." if added else "",
        f"Removed: {said(removed)}." if removed else "",
    ]
    if did.unknown:
        parts.append(f"Not in Messages, left out: {len(did.unknown)}.")
    if left is None and on_now:
        parts.append("No chat is chosen: disconnected.")
    return " ".join(p for p in parts if p) or "Saved. Nothing changed."


async def empty(cfg: Config) -> bool:
    """Takes every chat off the reader's list: no password is needed for fewer. False when the helper could not."""
    try:
        await helper.set_list(cfg.messages_reader, "", [])
    except helper.HelperError:
        return False
    return True


async def change_password(ctx: AuthContext, cfg: Config, old: str, new: str, again: str) -> str:
    service._him(ctx)  # noqa: SLF001
    if new != again:
        raise HubError(422, "the two new passwords are not the same")
    try:
        await helper.set_password(cfg.messages_reader, old, new)
    except helper.HelperError as e:
        raise _refused(e) from None
    return "The Messages password is changed."
