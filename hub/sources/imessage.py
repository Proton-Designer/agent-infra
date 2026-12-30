"""iMessage on the Mini as a source, read only: Apple's own database, ~/Library/Messages/chat.db (HUB_IMESSAGE_DB).

ONLY THE CHATS HE TICKED ARE READ. Every query that touches a message starts at the ticked chats (`_TICKED`, a join the SQL
itself cannot leave out) and takes nothing older than the moment the chat was ticked. Of every other chat `chats` asks for its
id, name, member count and last date, for the picker, and nothing else. All SQL on Apple's database is in this file.

WHY THIS CANNOT CHANGE OR LOCK APPLE'S DATABASE. The file is opened with the URI `mode=ro` (and `PRAGMA query_only`), so
SQLite refuses every write and never checkpoints the write-ahead log. One short read transaction per look, then the file is
closed again; it is never kept open. Messages keeps the database in WAL mode, where a reader and the writer do not wait for one
another; the reader only notes its place in the `-shm` file, as every reader of a WAL database has to, and while it reads (a few
milliseconds, at most DEADLINE_S) a checkpoint cannot drop what it is still looking at. `immutable=1` is NOT used: it would
tell SQLite the file never changes, so it would skip the locks and the write-ahead log and read old or half-written pages.

Nothing here stores or logs a word, a name or a handle, and no error carries the database's own text: a SourceError has our
own short code. The text of a message is read only by `fetch`, when it is sorted."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiosqlite

from hub.collectors.config import Config
from hub.db.conn import Database
from hub.items import store
from hub.items.store import iso, when
from hub.sources import hand as handing
from hub.sources.base import Message, Pointer, SourceError
from hub.sources.text import line, plain

log = logging.getLogger("hub.sources")

HUB_KEY = "imessage_hub"  # hub_state: what the hub itself last got from Messages: "<code> <time>"
BUSY_S = 1.0  # how long to wait for a lock of Messages
DEADLINE_S = 5.0  # one look takes no longer than this
PASS = 500  # messages a pass; what is left waits for the next
OVERLAP = 100  # row numbers looked at again: a message can get its chat a moment after its row
LATE = timedelta(hours=1)  # ... but only a fresh one is taken from there
MAX_BLOB = 4_000_000
MAX_RAW = 32_000  # characters of the plain `text` column
EPOCH = 978_307_200  # 2001-01-01 UTC, where Apple's time starts
GROUP_STYLE, ONE_STYLE = 43, 45


@dataclass(frozen=True, repr=False)
class Chat:
    """One chat as the picker shows it."""

    id: str  # Apple's guid of the chat
    name: str  # outside words
    group: bool
    members: int
    last: datetime | None
    also: str = ""  # searched, never shown: the full handles of an unnamed chat

    def __repr__(self) -> str:
        return f"Chat(group={self.group}, members={self.members})"


# ---- opening -------------------------------------------------------------------------------------
def _error(e: sqlite3.Error) -> SourceError:
    """Our own word for what SQLite said. Its text is never passed on."""
    name = str(getattr(e, "sqlite_errorname", "") or "")
    if name.startswith(("SQLITE_CANTOPEN", "SQLITE_AUTH", "SQLITE_PERM")):
        return SourceError("signed_out", "no_access")  # Full Disk Access is missing
    if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_PROTOCOL")):
        return SourceError("transient", "locked")
    if name.startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB")):
        return SourceError("transient", "malformed")
    if name.startswith("SQLITE_INTERRUPT"):
        return SourceError("transient", "slow")
    return SourceError("transient", "unreadable")


@contextmanager
def _opened(path: str) -> Iterator[sqlite3.Connection]:
    file = Path(path).expanduser()
    try:
        os.stat(file)
    except FileNotFoundError:
        raise SourceError("gone", "no_database") from None
    except PermissionError:
        raise SourceError("signed_out", "no_access") from None
    except (OSError, ValueError):
        raise SourceError("transient", "unreadable") from None
    con = None
    try:
        uri = f"file:{quote(str(file.absolute()))}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=BUSY_S, isolation_level=None)
        # a broken byte must not become an error, which would quote the message
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        con.execute("PRAGMA query_only=ON")
        end = time.monotonic() + DEADLINE_S
        con.set_progress_handler(lambda: time.monotonic() > end, 10_000)
        con.execute("BEGIN")  # one look: every query sees the same moment
        yield con
    except SourceError:
        raise
    except sqlite3.Error as e:
        raise _error(e) from None
    except Exception:  # noqa: BLE001  whatever it says may quote a row
        raise SourceError("transient", "unreadable") from None
    finally:
        if con is not None:
            con.close()


async def _in_thread[T](path: str, read: Callable[[sqlite3.Connection], T]) -> T:
    def run() -> T:
        with _opened(path) as con:
            return read(con)

    return await asyncio.to_thread(run)


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    """Which columns this macOS has. `table` is a name of this module."""
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _marks(n: int) -> str:
    return ",".join("?" * n)


def _when(value: Any) -> datetime | None:
    """Apple's time: nanoseconds since 2001, on old systems seconds."""
    if not isinstance(value, int | float) or value <= 0:
        return None
    seconds = value / 1e9 if value > 100_000_000_000 else value
    try:
        return datetime.fromtimestamp(seconds + EPOCH, UTC)
    except (ValueError, OverflowError, OSError):
        return None


# ---- the picker: of a chat that is not ticked, this and no more ------------------------------------
def short(handle: str) -> str:
    """A number or address, short enough to stand in a list of several."""
    if "@" in handle:
        return f"{handle.partition('@')[0][:14]}@..."
    if len(handle) > 6 and handle[0] in "+0123456789":
        return f"...{handle[-4:]}"
    return handle[:20]


_LAST = (
    "(SELECT m.date FROM chat_message_join j CROSS JOIN message m ON m.ROWID=j.message_id"
    " WHERE j.chat_id=c.ROWID ORDER BY j.message_id DESC LIMIT 1)"
)


def _chats(con: sqlite3.Connection, only: str | None = None) -> list[Chat]:
    style = "c.style" if "style" in _columns(con, "chat") else "NULL"
    named = "c.display_name" if "display_name" in _columns(con, "chat") else "NULL"
    where, args = ("", ()) if only is None else (" WHERE c.guid=?", (only,))
    rows = con.execute(
        f"SELECT c.ROWID, c.guid, {named}, {style},"  # noqa: S608  names of this module
        f" (SELECT COUNT(*) FROM chat_handle_join h WHERE h.chat_id=c.ROWID), {_LAST} FROM chat c{where}",
        args,
    ).fetchall()
    out = []
    for rowid, guid, name, kind, members, last in rows:
        if not isinstance(guid, str) or not guid:
            continue
        group = kind == GROUP_STYLE if kind in (GROUP_STYLE, ONE_STYLE) else members > 1
        title, also = line(str(name or ""), 120), ""
        if not title:  # only then are its members' handles asked for
            handles = [
                str(r[0])
                for r in con.execute(
                    "SELECT h.id FROM chat_handle_join j JOIN handle h ON h.ROWID=j.handle_id"
                    " WHERE j.chat_id=? ORDER BY h.id LIMIT 12",
                    (rowid,),
                )
                if r[0]
            ]
            shown = [short(h) for h in handles[:5]] if group else handles[:1]
            more = f" +{members - 5}" if group and members > 5 else ""
            title = line(", ".join(shown), 120) + more or "A chat without a name"
            also = line(" ".join(handles), 600)
        out.append(Chat(guid, title, group, members, _when(last), also))
    out.sort(key=lambda c: (c.last or datetime.min.replace(tzinfo=UTC), c.id), reverse=True)
    return out


async def chats(path: str) -> list[Chat]:
    """Every chat, the one with the newest message first. Raises SourceError."""
    return await _in_thread(path, _chats)


async def chat(path: str, chat_id: str) -> Chat | None:
    got = await _in_thread(path, lambda con: _chats(con, chat_id))
    return got[0] if got else None


# ---- the text of a newer message ---------------------------------------------------------------
def body_text(blob: object) -> str | None:
    """The string inside `attributedBody`, an NSAttributedString in Apple's old "typedstream" form. After the class name
    NSString stand the marker `84 01 2B`, the length (one byte; 81 = two follow, 82 = four follow) and that many bytes of
    UTF-8, closed by 86. None whenever anything is not as expected; it never raises."""
    if not isinstance(blob, bytes) or len(blob) > MAX_BLOB or blob[2:13] != b"streamtyped":
        return None
    name = blob.find(b"NSString")
    if name < 0:
        return None
    mark = blob.find(b"\x84\x01+", name + 8, name + 20)
    if mark < 0 or mark + 3 >= len(blob):
        return None
    at = mark + 3
    n, at = blob[at], at + 1
    if n in (0x81, 0x82):
        wide = 2 if n == 0x81 else 4
        if at + wide > len(blob):
            return None
        n, at = int.from_bytes(blob[at : at + wide], "little"), at + wide
    elif n >= 0x80:
        return None
    if at + n >= len(blob) or blob[at + n] != 0x86:
        return None
    try:
        return blob[at : at + n].decode("utf-8")
    except UnicodeDecodeError:
        return None


# ---- messages of ticked chats ------------------------------------------------------------------
_SECONDS = "CASE WHEN m.date > 100000000000 THEN m.date / 1000000000.0 ELSE m.date END"
# the only way to a message: from the ticked chats, and nothing older than the tick
_TICKED = (
    "WITH ticked(guid, since) AS (VALUES {})"
    " SELECT {} FROM ticked t CROSS JOIN chat c ON c.guid = t.guid"
    " CROSS JOIN chat_message_join j ON j.chat_id = c.ROWID"
    " CROSS JOIN message m ON m.ROWID = j.message_id"
)


def _ticked(ticked: Mapping[str, datetime], fields: str, rest: str) -> tuple[str, list[Any]]:
    values = ",".join("(?,?)" for _ in ticked)
    args = [x for guid, since in ticked.items() for x in (guid, since.timestamp() - EPOCH)]
    return _TICKED.format(values, fields) + rest, args


def _is_message(columns: set[str]) -> str:
    """SQL: not a system row ("someone joined", a new name), not a tapback, not unsent."""
    out = [f"{_SECONDS} >= t.since"]
    if "item_type" in columns:
        out.append("COALESCE(m.item_type, 0) = 0")
    if "associated_message_type" in columns:
        out.append("COALESCE(m.associated_message_type, 0) NOT BETWEEN 1000 AND 3999")
    if "date_retracted" in columns:
        out.append("COALESCE(m.date_retracted, 0) = 0")
    if {"date_edited", "is_empty"} <= columns:
        out.append("NOT (COALESCE(m.date_edited, 0) > 0 AND COALESCE(m.is_empty, 0) = 1)")
    return " AND ".join(out)


@dataclass(frozen=True)
class _New:
    top: int  # the newest row number there is
    cursor: int  # where the next pass starts
    rows: list[tuple[str, str, datetime, int]]  # guid, chat, time, row number


def _new(con: sqlite3.Connection, ticked: Mapping[str, datetime], cursor: int | None) -> _New:
    """Ids and times of what is new. No text, no sender."""
    top = int(con.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0])
    if cursor is None or cursor == top or not ticked:  # first look, or nothing new: cheap
        return _New(top, top, [])
    start = max(0, min(cursor, top) - OVERLAP)
    sql, args = _ticked(
        ticked,
        "m.guid, c.guid, m.date, m.ROWID",
        f" WHERE j.message_id > ? AND {_is_message(_columns(con, 'message'))}"
        " ORDER BY m.ROWID LIMIT ?",
    )
    found = con.execute(sql, [*args, start, PASS + OVERLAP]).fetchall()
    rows = [
        (str(guid), str(chat_id), at, int(rowid))
        for guid, chat_id, date, rowid in found
        if guid and (at := _when(date)) is not None
    ]
    end = int(found[-1][3]) if len(found) == PASS + OVERLAP else top
    return _New(top, end, rows)


def _attached(con: sqlite3.Connection, rowid: int, audio: bool) -> str:
    """What came with a message, in two words. Never the file or its name."""
    kinds: list[str] = []
    if _columns(con, "attachment"):
        kinds = [
            str(r[0] or "")
            for r in con.execute(
                "SELECT a.mime_type FROM message_attachment_join j JOIN attachment a ON a.ROWID=j.attachment_id"
                " WHERE j.message_id=? LIMIT 50",
                (rowid,),
            )
        ]
    if len(kinds) > 1:
        return f"{len(kinds)} attachments"
    mime = kinds[0] if kinds else ""
    if audio or mime.startswith("audio/"):
        return "a voice message"
    if mime.startswith("image/"):
        return "a photo"
    if mime.startswith("video/"):
        return "a video"
    return "a file"


@dataclass(frozen=True, repr=False)
class _Row:
    guid: str
    chat: str
    at: datetime
    mine: bool
    sender: str
    text: str
    how: str  # plain | body | attached | unread

    def __repr__(self) -> str:
        return f"_Row({self.guid})"


def _rows(
    con: sqlite3.Connection, ticked: Mapping[str, datetime], rest: str, more: Sequence[Any]
) -> list[_Row]:
    have = _columns(con, "message")

    def column(name: str, expr: str = "") -> str:
        return (expr or f"m.{name}") if name in have else "NULL"

    fields = ", ".join(
        (
            "m.guid, c.guid, m.date, m.is_from_me, m.ROWID",
            "(SELECT h.id FROM handle h WHERE h.ROWID = m.handle_id)",
            f"substr(m.text, 1, {MAX_RAW})",
            column(
                "attributedBody",
                f"CASE WHEN length(m.attributedBody) <= {MAX_BLOB} THEN m.attributedBody END",
            ),
            column("cache_has_attachments"),
            column("is_audio_message"),
        )
    )
    sql, args = _ticked(ticked, fields, f" WHERE {_is_message(have)} AND {rest}")
    out = []
    for guid, chat_id, date, mine, rowid, handle, text, blob, files, audio in con.execute(
        sql, [*args, *more]
    ).fetchall():
        at = _when(date)
        if not guid or at is None:
            continue
        how, said = "plain", str(text or "").replace("\ufffc", "").strip()
        if not said:
            how, said = "body", (body_text(blob) or "").replace("\ufffc", "").strip()
        if not said:
            how, said = (
                ("attached", _attached(con, rowid, bool(audio))) if files else ("unread", "")
            )
        out.append(
            _Row(str(guid), str(chat_id), at, bool(mine), str(handle or ""), said, how)
        )  # fmt: skip
    return out


def _messages(
    con: sqlite3.Connection,
    source_id: str,
    ticked: Mapping[str, datetime],
    pointers: Sequence[Pointer],
) -> list[Message]:
    wanted = {p.outside_id: p for p in pointers if p.thread_id in ticked}
    ids = list(wanted)
    titles: dict[str, str] = {}
    out: dict[str, Message] = {}
    for i in range(0, len(ids), 500):
        part = ids[i : i + 500]
        for r in _rows(con, ticked, f"m.guid IN ({_marks(len(part))})", part):
            p = wanted[r.guid]
            if r.chat != p.thread_id or not r.text:
                continue
            if r.chat not in titles:
                found = _chats(con, r.chat)
                titles[r.chat] = found[0].name if found else ""
            sender = "me" if r.mine else line(r.sender)
            out[r.guid] = Message(
                source_id,
                p.outside_id,
                p.thread_id,
                r.at,
                sender,
                titles[r.chat],
                plain(r.text),
                r.mine,
            )
    return [out[i] for i in ids if i in out]


# ---- the hub's side ----------------------------------------------------------------------------
async def ticked(db: Database, source_id: str) -> dict[str, datetime]:
    """The chats he ticked, and since when."""
    rows = await db.fetchall(
        "SELECT chat_id, since FROM source_chats WHERE source_id=?", (source_id,)
    )
    return {r["chat_id"]: at for r in rows if (at := when(r["since"])) is not None}


async def note(c: aiosqlite.Connection, code: str, now: datetime) -> None:
    """What the hub got from Messages, for the page and the proof (scripts/board_check_messages.py)."""
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'hub') ON CONFLICT(key)"
        " DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (HUB_KEY, f"{code} {iso(now)}", iso(now)),
    )


async def last_code(db: Database) -> str:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (HUB_KEY,))
    return row["value"].partition(" ")[0] if row else ""


async def run_once(db: Database, now: datetime, cfg: Config, *, name: str) -> None:
    """One pass: ids of the new messages of ticked chats, and the row number reached, in one transaction. Raises SourceError."""
    row = await db.fetchone(
        "SELECT on_since, last_ok, cursor FROM collectors WHERE name=?", (name,)
    )
    if row is None or row["on_since"] is None:
        return
    hand = await handing.begin(db, name, cfg)
    if hand is None or not hand.source_id:
        return
    kept = str(row["cursor"] or "") if row["last_ok"] else ""
    cursor = int(kept) if kept.isdecimal() else None  # first switch-on: from now on
    chosen = await ticked(db, hand.source_id)
    try:
        got = await _in_thread(cfg.imessage_db, lambda con: _new(con, chosen, cursor))
    except SourceError as e:
        async with db.write() as c:
            await note(c, e.code, now)
        raise
    async with db.write() as c:
        if await handing.stopped(db, hand):
            return
        still = await ticked(db, hand.source_id)  # one he unticked meanwhile is left out
        for guid, chat_id, at, rowid in got.rows:
            since = still.get(chat_id)
            if since is None or at < since:
                continue
            if cursor is not None and rowid <= min(cursor, got.top) and now - at > LATE:
                continue
            await handing.put(db, c, hand, cfg, guid, chat_id, at, now)
        await store.collector_ok(c, name, now, str(got.cursor))
        await note(c, "ok", now)


class IMessage:
    def __init__(self, db: Database, source_id: str, name: str, cfg: Config) -> None:
        self.db, self.source_id, self.name, self.cfg = db, source_id, name, cfg

    async def poll(self, db: Database, now: datetime) -> None:
        await run_once(db, now, self.cfg, name=self.name)

    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]:
        mine = [p for p in pointers if p.source_id == self.source_id]
        chosen = await ticked(self.db, self.source_id)
        if not mine or not chosen:
            return []
        got = await _in_thread(
            self.cfg.imessage_db, lambda con: _messages(con, self.source_id, chosen, mine)
        )
        still = await ticked(self.db, self.source_id)
        return [m for m in got if m.thread_id in still]


# ---- the proof ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class Check:
    """Numbers and one date. Nothing else."""

    chats: int
    newest: datetime | None
    read: int  # of the newest messages of ticked chats that were looked at
    plain: int
    body: int
    attached: int
    unread: int


def check(path: str, chosen: Mapping[str, datetime], n: int) -> Check:
    """For scripts/board_check_messages.py. Raises SourceError."""
    with _opened(path) as con:
        count = int(con.execute("SELECT COUNT(*) FROM chat").fetchone()[0])
        row = con.execute("SELECT date FROM message ORDER BY ROWID DESC LIMIT 1").fetchone()
        rows = _rows(con, chosen, "1 ORDER BY m.ROWID DESC LIMIT ?", [n]) if chosen else []
    how = [r.how for r in rows]
    return Check(
        count,
        _when(row[0]) if row else None,
        len(rows),
        how.count("plain"),
        how.count("body"),
        how.count("attached"),
        how.count("unread"),
    )
