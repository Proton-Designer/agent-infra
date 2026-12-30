"""iMessage on the Mini as a source, read only, through the Messages reader (integrations/messages-reader/reader.c).

THE HUB NEVER OPENS APPLE'S DATABASE. macOS gives Full Disk Access per program, and the hub's Python is shared by every script
on the Mac, so only the small reader has it. The hub asks it over the unix socket `reader.sock` in HUB_MESSAGES_READER.

ONLY THE CHATS HE TICKED ARE READ, twice over. The reader has its own list of allowed chats, which only root can write: the
hub cannot, and no other program of his either. A second program of root's, chats-helper (hub/sources/chats_helper.py), writes
it for the console after checking the Messages password. The hub also writes what he ticked into a file (`publish`, a WISH and
no more) for the fallback, allow-chats, which shows the change by name and takes it over with sudo. The reader
gives no message of any other chat and none from before that moment. The hub drops them too: whatever comes over the socket is
outside data, checked for its shape, its size and its chat. Of every other chat `chats` gets the id, name, member handles,
member count and last date, for the picker, and nothing else.

Nothing here stores or logs a word, a name or a handle, and no error carries what was received: a SourceError has our own
short code. The text of a message is asked for only by `fetch`, when it is sorted, and by the proof (`check`)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import stat
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from hub.collectors.config import Config
from hub.db.conn import Database
from hub.items import store
from hub.items.store import iso, when
from hub.sources import hand as handing
from hub.sources.base import ErrorKind, Message, Pointer, SourceError
from hub.sources.text import line, plain

log = logging.getLogger("hub.sources")

HUB_KEY = "imessage_hub"  # hub_state: what the hub itself last got from Messages: "<code> <time>"
READER_VERSION = 3  # SOURCE_VERSION of reader.c that this hub expects
SOCKET = "reader.sock"  # its name in the folder, fixed in the reader
TIMEOUT_S = 20.0  # one request, the reader's own limits included
MAX_ANSWER = 12_000_000  # bytes of one answer
PASS = 500  # messages a pass; what is left waits for the next
OVERLAP = 100  # row numbers looked at again: a message can get its chat a moment after its row
LATE = timedelta(hours=1)  # ... but only one that was fresh at the last pass is taken from there
PAGE = 1000  # the reader's most rows a request
MAX_BLOB = 4_000_000
MAX_RAW = 32_000  # characters of the plain `text` column
MAX_ID, MAX_GUID, ALLOW_CHATS = 500, 200, 256  # as the reader has them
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


# ---- asking the reader -----------------------------------------------------------------------------
# what the reader says, and what that means for the source; its words are the only ones passed on
_SAID: dict[str, tuple[ErrorKind, str]] = {
    "no_access": ("signed_out", "no_access"),  # Full Disk Access is missing
    "no_database": ("gone", "no_database"),
    "busy": ("transient", "busy"),
    "malformed": ("transient", "malformed"),
}


def _bad() -> SourceError:
    return SourceError("transient", "bad_answer")


@dataclass(frozen=True, repr=False)
class _Answer:
    rows: list[dict[str, Any]]
    end: dict[str, Any]

    @property
    def version(self) -> int:
        return _int(self.end.get("version")) or 0


def _parsed(data: bytes) -> _Answer:
    """The lines of one answer: rows, then the end line, or one error line."""
    if not data.endswith(b"\n"):
        raise _bad()
    try:
        lines = [json.loads(x) for x in data[:-1].split(b"\n")]
    except Exception:  # noqa: BLE001  whatever it says may quote the answer
        raise _bad() from None
    if not all(isinstance(x, dict) for x in lines):
        raise _bad()
    rows, end = lines[:-1], lines[-1]
    if "error" in end:
        said = end["error"]
        raise SourceError(*_SAID[said]) if isinstance(said, str) and said in _SAID else _bad()
    if end.get("end") is not True or any("end" in r or "error" in r for r in rows):
        raise _bad()
    return _Answer(rows, end)


def _socket(folder: str) -> str:
    return os.path.join(os.path.expanduser(folder), SOCKET)


async def _ask(folder: str, request: str) -> _Answer:
    """One request, one connection. Raises SourceError."""
    data = bytearray()
    try:
        async with asyncio.timeout(TIMEOUT_S):
            reader, writer = await asyncio.open_unix_connection(_socket(folder))
            try:
                writer.write(request.encode() + b"\n")
                await writer.drain()
                while chunk := await reader.read(65536):
                    data += chunk
                    if len(data) > MAX_ANSWER:
                        raise _bad()
            finally:
                writer.close()
    except TimeoutError:
        raise SourceError("transient", "slow") from None
    except (OSError, ValueError):
        raise SourceError("transient", "no_reader") from None
    return _parsed(bytes(data))


# ---- what came is outside data -----------------------------------------------------------------------
def _int(value: Any) -> int | None:
    return value if type(value) is int and -(2**63) <= value < 2**63 else None


def _str(value: Any, most: int) -> str:
    if not isinstance(value, str):
        return ""
    return value[:most].encode("utf-8", "replace").decode()  # no lone surrogates


def _when(value: Any) -> datetime | None:
    """Apple's time: nanoseconds since 2001, on old systems seconds."""
    if not isinstance(value, int | float) or value <= 0:
        return None
    seconds = value / 1e9 if value > 100_000_000_000 else value
    try:
        return datetime.fromtimestamp(seconds + EPOCH, UTC)
    except (ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class _Head:
    """One row of NEW or READ, as far as the two are alike."""

    guid: str
    chat: str
    at: datetime
    row: int
    real: bool  # not a system row ("someone joined"), not a tapback, not unsent


def _head(r: Mapping[str, Any]) -> _Head | None:
    guid, chat_id = _str(r.get("id"), MAX_GUID), _str(r.get("chat"), MAX_ID)
    at, row = _when(_int(r.get("date"))), _int(r.get("row"))
    item, assoc = _int(r.get("item")), _int(r.get("assoc"))
    if not guid or not chat_id or at is None or row is None or item is None or assoc is None:
        return None
    real = (
        item == 0 and not 1000 <= assoc <= 3999 and r.get("retracted") == 0 and r.get("unsent") == 0
    )
    return _Head(guid, chat_id, at, row, real)


def _wanted(h: _Head, chosen: Mapping[str, datetime]) -> bool:
    """A message of a ticked chat, not older than the tick. The reader has this rule too."""
    since = chosen.get(h.chat)
    # to the millisecond, as the tick is stored
    return h.real and since is not None and h.at >= since - timedelta(milliseconds=1)


# ---- the picker: of a chat that is not ticked, this and no more ------------------------------------
def short(handle: str) -> str:
    """A number or address, short enough to stand in a list of several."""
    if "@" in handle:
        return f"{handle.partition('@')[0][:14]}@..."
    if len(handle) > 6 and handle[0] in "+0123456789":
        return f"...{handle[-4:]}"
    return handle[:20]


def _chat_of(r: Mapping[str, Any]) -> Chat | None:
    guid = _str(r.get("id"), MAX_ID)
    if not guid:
        return None
    kind, members = _int(r.get("style")), max(0, min(_int(r.get("members")) or 0, 100_000))
    group = kind == GROUP_STYLE if kind in (GROUP_STYLE, ONE_STYLE) else members > 1
    title, also = line(_str(r.get("name"), 480), 120), ""
    if not title:
        raw = r.get("handles")
        handles = [h for x in (raw if isinstance(raw, list) else [])[:12] if (h := _str(x, 128))]
        shown = [short(h) for h in handles[:5]] if group else handles[:1]
        more = f" +{members - 5}" if group and members > 5 else ""
        title = line(", ".join(shown), 120) + more or "A chat without a name"
        also = line(" ".join(handles), 600)
    return Chat(guid, title, group, members, _when(_int(r.get("date"))), also)


@dataclass(frozen=True, repr=False)
class Listing:
    chats: list[Chat]  # the one with the newest message first
    old: bool  # the installed reader is older than this hub expects


async def listing(folder: str) -> Listing:
    """Every chat. Raises SourceError."""
    got = await _ask(folder, "CHATS")
    out = {c.id: c for r in got.rows if (c := _chat_of(r)) is not None}
    found = sorted(
        out.values(), key=lambda c: (c.last or datetime.min.replace(tzinfo=UTC), c.id), reverse=True
    )
    return Listing(found, got.version < READER_VERSION)


async def chats(folder: str) -> list[Chat]:
    return (await listing(folder)).chats


async def chat(folder: str, chat_id: str) -> Chat | None:
    return next((c for c in await chats(folder) if c.id == chat_id), None)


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


# ---- one message -----------------------------------------------------------------------------------
def _attached(mimes: object, audio: bool) -> str:
    """What came with a message, in two words. Never the file or its name."""
    kinds = [_str(k, 128) for k in mimes[:50]] if isinstance(mimes, list) else []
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


def _said(r: Mapping[str, Any]) -> tuple[str, str]:
    """The words, and where they came from: plain | body | attached | unread."""
    said = _str(r.get("text"), MAX_RAW).replace("\ufffc", "").strip()
    if said:
        return "plain", said
    raw, blob = r.get("body"), None
    if isinstance(raw, str) and len(raw) <= 2 * MAX_BLOB:
        with suppress(ValueError):
            blob = bytes.fromhex(raw)
    said = (body_text(blob) or "").replace("\ufffc", "").strip()
    if said:
        return "body", said
    if r.get("files") == 1:
        return "attached", _attached(r.get("attach"), r.get("audio") == 1)
    return "unread", ""


def _asks(guid: str) -> bool:
    """Can this id stand in a request line?"""
    return 0 < len(guid.encode()) <= MAX_GUID and all(c > " " and c != "\x7f" for c in guid)


async def _read(
    folder: str, guid: str, chosen: Mapping[str, datetime], chat_id: str | None = None
) -> tuple[_Head, dict[str, Any]] | None:
    if not _asks(guid):
        return None
    got = await _ask(folder, f"READ {guid}")
    _listed(got)
    for r in got.rows:
        h = _head(r)
        if h and h.guid == guid and _wanted(h, chosen) and chat_id in (None, h.chat):
            return h, r
    return None


def _listed(got: _Answer) -> None:
    """The reader has a list that counts, be it an empty one. Else its empty answer would pass for "nothing new"."""
    if (_int(got.end.get("allowed")) or 0) < 0:
        raise SourceError("transient", "no_allow")


async def allowed(folder: str) -> dict[str, datetime]:
    """The chats the reader may read, and from when. Raises SourceError."""
    got = await _ask(folder, "LIST")
    _listed(got)
    out = {}
    for r in got.rows[:ALLOW_CHATS]:
        chat_id, micros = _str(r.get("id"), MAX_ID), _int(r.get("since"))
        if not chat_id or micros is None or micros < 0:
            raise _bad()
        try:
            out[chat_id] = datetime.fromtimestamp(micros / 1_000_000, UTC)
        except (ValueError, OverflowError, OSError):
            raise _bad() from None
    return out


# ---- the wish --------------------------------------------------------------------------------------
def _lines(chosen: Mapping[str, Any]) -> bytes:
    out = []
    for chat_id in chosen:
        raw = chat_id.encode("utf-8", "replace")
        if 0 < len(raw) <= MAX_ID and all(c >= " " and c != "\x7f" for c in chat_id):
            out.append(raw + b"\n")
    return b"".join(sorted(out)[:ALLOW_CHATS])


def _current(path: str) -> bytes | None:
    """The wish as it stands, only when it is a plain file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        return os.read(fd, 200_000) if stat.S_ISREG(os.fstat(fd).st_mode) else None
    finally:
        os.close(fd)


def write_wish(path: str, chosen: Mapping[str, Any]) -> None:
    """Makes the wish say `chosen`, ids alone, atomically, mode 0600, if it differs. Raises SourceError."""
    target = os.path.expanduser(path)
    content = _lines(chosen)
    now = _current(target)
    if now == content or (now is None and not content and not os.path.lexists(target)):
        return
    new = f"{target}.{secrets.token_hex(8)}"
    try:
        os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(new, target)
    except OSError:
        with suppress(OSError):
            os.unlink(new)
        raise SourceError("transient", "no_wish") from None


async def publish(db: Database, cfg: Config) -> None:
    """His ticks into the wish, after a press and at a turn of the loop. Read and written inside one write of the database, so
    that an older look never overwrites a newer one. A failure is said and does not stop the caller: nothing is read by it."""
    if not cfg.messages_wish:
        return
    try:
        async with db.write() as c:
            async with c.execute("SELECT 1 FROM sources WHERE kind='imessage'") as cur:
                if (
                    await cur.fetchone() is None
                ):  # never chosen here: a second hub on the machine leaves the real one's alone
                    return
            async with c.execute(
                "SELECT t.chat_id FROM source_chats t JOIN sources s ON s.id = t.source_id WHERE s.kind='imessage'"
            ) as cur:
                chosen = {r["chat_id"]: None for r in await cur.fetchall()}
            write_wish(cfg.messages_wish, chosen)
    except SourceError as e:
        log.warning("messages reader: the choice of chats was not written (%s)", e.code)


async def _connected(db: Database, source_id: str) -> bool:
    row = await db.fetchone("SELECT state FROM sources WHERE id=?", (source_id,))
    return bool(row and row["state"] == "on")


# ---- the hub's side ----------------------------------------------------------------------------
@dataclass(frozen=True)
class _New:
    top: int  # the newest row number there is
    cursor: int  # where the next pass starts
    rows: list[_Head]
    old: bool  # the installed reader is older than this hub expects


async def _new(folder: str, chosen: Mapping[str, datetime], cursor: int | None) -> _New:
    """Ids and times of what is new. No text, no sender."""
    got = await _ask(folder, "HEAD")
    top, old = _int(got.end.get("head")), got.version < READER_VERSION
    if top is None or top < 0:
        raise _bad()
    # looked at also when no row is newer: the last one may have got its chat since
    if cursor is None or not chosen:
        return _New(top, top, [], old)
    start = max(0, min(cursor, top) - OVERLAP)
    limit = min(PASS + OVERLAP, PAGE)
    got = await _ask(folder, f"NEW {start} {limit}")
    _listed(got)
    raw = got.rows[:limit]
    heads = [h for r in raw if (h := _head(r)) is not None]
    end = top
    if len(raw) >= limit or got.end.get("more") is True:
        last = _int(raw[-1].get("row")) if raw else None
        if last is None:
            raise _bad()
        end = max(start, min(last, top))
    return _New(top, end, [h for h in heads if h.row > start and _wanted(h, chosen)], old)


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


def code_of(old: bool, waits: bool) -> str:
    """`waits`: what he ticked and what the reader may read are not the same: Save brings them into line."""
    return "old_reader" if old else "waits" if waits else "ok"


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
    last = when(row["last_ok"]) or now
    try:
        chosen = await ticked(db, hand.source_id)
        # before the messages: one allowed in between is only said to wait once too often
        may = await allowed(cfg.messages_reader)
        got = await _new(cfg.messages_reader, chosen, cursor)
    except SourceError as e:
        async with db.write() as c:
            await note(c, e.code, now)
        raise
    async with db.write() as c:
        if await handing.stopped(db, hand):
            return
        still = await ticked(db, hand.source_id)  # one he unticked meanwhile is left out
        for h in got.rows:
            since = still.get(h.chat)
            if since is None or not _wanted(h, still):
                continue
            # from the last pass on, not from now: a night without a pass must not make a message old that joined just after it
            if cursor is not None and h.row <= min(cursor, got.top) and h.at < last - LATE:
                continue
            await handing.put(db, c, hand, cfg, h.guid, h.chat, h.at, now)
        await store.collector_ok(c, name, now, str(got.cursor))
        await note(c, code_of(got.old, set(may) != set(still)), now)


class IMessage:
    def __init__(self, db: Database, source_id: str, name: str, cfg: Config) -> None:
        self.db, self.source_id, self.name, self.cfg = db, source_id, name, cfg

    async def poll(self, db: Database, now: datetime) -> None:
        await run_once(db, now, self.cfg, name=self.name)

    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]:
        mine = [p for p in pointers if p.source_id == self.source_id]
        chosen = await ticked(self.db, self.source_id)
        wanted = {p.outside_id: p for p in mine if p.thread_id in chosen}
        if not wanted:
            return []
        if not await _connected(self.db, self.source_id):  # nothing is read
            return []
        folder = self.cfg.messages_reader
        titles = {c.id: c.name for c in await chats(folder) if c.id in chosen}
        out: list[Message] = []
        for guid, p in wanted.items():
            found = await _read(folder, guid, chosen, p.thread_id)
            if found is None:
                continue
            h, r = found
            _how, said = _said(r)
            if not said:  # it was said, and its words cannot be read: he is told, it is not dropped
                out.append(
                    Message(
                        self.source_id, p.outside_id, p.thread_id, h.at, "", "", "", unreadable=True
                    )
                )
                continue
            outgoing = r.get("mine") == 1
            sender = "me" if outgoing else line(_str(r.get("handle"), 128))
            out.append(
                Message(
                    self.source_id,
                    p.outside_id,
                    p.thread_id,
                    h.at,
                    sender,
                    titles.get(h.chat, ""),
                    plain(said),
                    outgoing,
                )
            )
        still = await ticked(self.db, self.source_id)
        return [m for m in out if m.thread_id in still]


# ---- the proof ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class Check:
    """Numbers, a date and code words. Nothing else."""

    version: int
    db: str  # "ok" or the reader's code word
    chats: int
    newest: datetime | None
    allowed: int  # chats on the reader's list; -1: missing or not as it must be
    read: int = 0  # of the newest messages of ticked chats that were looked at
    plain: int = 0
    body: int = 0
    attached: int = 0
    unread: int = 0


async def check(folder: str, chosen: Mapping[str, datetime], n: int) -> Check:
    """For scripts/board_check_messages.py. Writes nothing: the reader gives what its list allows. Raises SourceError."""
    got = await _ask(folder, "CHECK")
    db = got.end.get("db")
    base = Check(
        got.version,
        db if isinstance(db, str) and (db == "ok" or db in _SAID) else "bad_answer",
        _int(got.end.get("chats")) or 0,
        _when(_int(got.end.get("newest"))),
        a if (a := _int(got.end.get("allowed"))) is not None else -1,
    )
    if base.db != "ok" or not chosen or base.allowed <= 0:
        return base
    newest: deque[_Head] = deque(maxlen=n)
    after = 0
    for _ in range(1000):  # a million messages since the ticks at most
        page = await _ask(folder, f"NEW {after} {PAGE}")
        heads = [h for r in page.rows[:PAGE] if (h := _head(r)) is not None]
        newest.extend(h for h in heads if _wanted(h, chosen))
        last = max((h.row for h in heads), default=after)
        if (len(page.rows) < PAGE and page.end.get("more") is not True) or last <= after:
            break
        after = last
    how: list[str] = []
    for h in newest:
        found = await _read(folder, h.guid, chosen, h.chat)
        if found is not None:
            how.append(_said(found[1])[0])
    return Check(
        base.version,
        base.db,
        base.chats,
        base.newest,
        base.allowed,
        len(how),
        how.count("plain"),
        how.count("body"),
        how.count("attached"),
        how.count("unread"),
    )
