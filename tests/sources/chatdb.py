"""A made-up Messages database with Apple's table and column names, in the newer and the older layout, and our own writer of
the "typedstream" bytes of `attributedBody`. Every name, number and word in it is made up."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

EPOCH = 978_307_200

SCHEMA = """
CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, style INTEGER,
  chat_identifier TEXT, service_name TEXT, room_name TEXT, display_name TEXT);
CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, service TEXT NOT NULL);
CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, text TEXT,
  handle_id INTEGER DEFAULT 0, date INTEGER, is_from_me INTEGER DEFAULT 0, cache_has_attachments INTEGER DEFAULT 0,
  item_type INTEGER DEFAULT 0, group_title TEXT, group_action_type INTEGER DEFAULT 0,
  associated_message_guid TEXT, associated_message_type INTEGER DEFAULT 0, attributedBody BLOB{newer});
CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER, UNIQUE (chat_id, handle_id));
CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER{dated}, PRIMARY KEY (chat_id, message_id));
CREATE INDEX chat_message_join_idx_message_id_only ON chat_message_join(message_id);
CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT, filename TEXT, mime_type TEXT,
  transfer_name TEXT);
CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
"""
NEWER = ", date_retracted INTEGER DEFAULT 0, date_edited INTEGER DEFAULT 0, is_empty INTEGER DEFAULT 0, is_audio_message INTEGER DEFAULT 0"


def _length(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    if n <= 0x7FFF:
        return b"\x81" + n.to_bytes(2, "little")
    return b"\x82" + n.to_bytes(4, "little")


def _name(name: str) -> bytes:
    return bytes([len(name)]) + name.encode()


def archived(text: str, mutable: bool = False) -> bytes:
    """An NSAttributedString as Messages keeps it."""
    head = b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84"
    if mutable:
        head += _name("NSMutableAttributedString") + b"\x00\x84\x84"
    head += (
        _name("NSAttributedString")
        + b"\x00\x84\x84"
        + _name("NSObject")
        + b"\x00\x85\x92\x84\x84\x84"
    )
    if mutable:
        head += _name("NSMutableString") + b"\x01\x84\x84" + _name("NSString") + b"\x01\x95"
    else:
        head += _name("NSString") + b"\x01\x94"
    raw = text.encode()
    tail = (
        b"\x86\x84\x02iI\x01"
        + _length(len(text))
        + b"\x92\x84\x84\x84"
        + _name("NSDictionary")
        + b"\x00\x94\x86\x86"
    )
    return head + b"\x84\x01+" + _length(len(raw)) + raw + tail


class ChatDB:
    """What Messages would write. Each write is committed at once; the file is in WAL mode, as Apple's is."""

    def __init__(self, path: Path, *, older: bool = False) -> None:
        self.path, self.older = path, older
        self.con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(
            SCHEMA.format(
                newer="" if older else NEWER,
                dated="" if older else ", message_date INTEGER DEFAULT 0",
            )
        )
        self.n = 0

    def apple(self, at: datetime) -> int:
        seconds = at.timestamp() - EPOCH
        return int(seconds) if self.older else int(seconds * 1_000_000_000)

    def handle(self, value: str) -> int:
        row = self.con.execute("SELECT ROWID FROM handle WHERE id=?", (value,)).fetchone()
        if row:
            return row[0]
        return (
            self.con.execute(
                "INSERT INTO handle(id, service) VALUES (?, 'iMessage')", (value,)
            ).lastrowid
            or 0
        )

    def chat(self, guid: str, *members: str, name: str = "", group: bool | None = None) -> str:
        group = len(members) > 1 if group is None else group
        rowid = self.con.execute(
            "INSERT INTO chat(guid, style, chat_identifier, display_name) VALUES (?,?,?,?)",
            (guid, 43 if group else 45, guid.rsplit(";", 1)[-1], name),
        ).lastrowid
        for m in members:
            self.con.execute("INSERT INTO chat_handle_join VALUES (?,?)", (rowid, self.handle(m)))
        return guid

    def say(
        self, chat: str, at: datetime, text: str | None = None, *, sender: str = "+15550100001",
        body: bytes | None = None, attach: list[str] | None = None, join: bool = True, **columns: object,
    ) -> str:  # fmt: skip
        self.n += 1
        guid = f"MSG-{self.n:05d}"
        row: dict[str, object] = {
            "guid": guid, "text": text, "handle_id": self.handle(sender), "date": self.apple(at),
            "attributedBody": body, "cache_has_attachments": int(bool(attach)), **columns,
        }  # fmt: skip
        rowid = self.con.execute(
            f"INSERT INTO message({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            tuple(row.values()),
        ).lastrowid
        assert rowid
        if join:
            self.join(chat, rowid)
        for mime in attach or []:
            a = self.con.execute(
                "INSERT INTO attachment(filename, mime_type, transfer_name) VALUES (?,?,?)",
                (
                    f"~/Library/Messages/Attachments/secretfile-{self.n}",
                    mime,
                    f"secretfile-{self.n}",
                ),
            ).lastrowid
            self.con.execute("INSERT INTO message_attachment_join VALUES (?,?)", (rowid, a))
        return guid

    def join(self, chat: str, message_rowid: int) -> None:
        (chat_rowid,) = self.con.execute("SELECT ROWID FROM chat WHERE guid=?", (chat,)).fetchone()
        self.con.execute(
            "INSERT INTO chat_message_join(chat_id, message_id) VALUES (?,?)",
            (chat_rowid, message_rowid),
        )

    def change(self, guid: str, **columns: object) -> None:
        sets = ", ".join(f"{k}=?" for k in columns)
        self.con.execute(f"UPDATE message SET {sets} WHERE guid=?", (*columns.values(), guid))

    def delete(self, guid: str) -> None:
        self.con.execute(
            "DELETE FROM chat_message_join WHERE message_id IN (SELECT ROWID FROM message WHERE guid=?)",
            (guid,),
        )
        self.con.execute("DELETE FROM message WHERE guid=?", (guid,))

    def ago(self, now: datetime, **delta: float) -> datetime:
        return now - timedelta(**delta)
