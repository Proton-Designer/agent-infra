#!/usr/bin/env python3
"""Read-only proof for Board part E (docs/board/MINI-SETUP.md). Prints numbers, dates and code words, never a name, a number,
an address or a word of a message.

    uv run python scripts/board_check_messages.py --hub-db "$DB" [--reader FOLDER] [-n 200]

It talks to the Messages reader over its socket, as the hub does; it never opens Apple's database, so it needs no permission
of its own and may be run from any Terminal or over ssh. What the HUB last got is printed first, from hub.db. Exit 0 when both
are well."""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.config import Settings
from hub.items.store import when
from hub.sources import imessage
from hub.sources.base import SourceError

WHY = {
    "no_access": "no permission (Full Disk Access for the reader)",
    "no_database": "there is no Messages database",
    "busy": "it was busy: run it again",
    "malformed": "the database is not as expected",
    "no_reader": "the reader does not answer",
    "slow": "the reader took too long",
    "bad_answer": "the reader's answer could not be understood",
    "no_allow": "the reader has no list of allowed chats that counts",
    "waits": "it could read it; what is ticked and what the reader may read differ: press Choose chats in Settings, then Save",
    "old_reader": "it could read it, with a reader older than the hub expects",
}
WELL = ("ok", "old_reader", "waits")


def said(at: datetime | None) -> str:
    return f"{at.astimezone(ZoneInfo('America/Chicago')):%Y-%m-%d %H:%M} Chicago" if at else "none"


def hub_side(path: Path) -> tuple[dict[str, datetime], bool]:
    """Prints what the hub last got. Returns the ticked chats of a connected source and whether the hub is well."""
    print("The hub's own answer (from hub.db):")
    if not path.is_file():
        print("  hub database: not found (give --hub-db)")
        return {}, False
    con = sqlite3.connect(f"file:{quote(str(path.absolute()))}?mode=ro", uri=True, timeout=5)
    try:
        ticked = {
            chat_id: at
            for chat_id, since in con.execute(
                "SELECT chat_id, since FROM source_chats WHERE source_id='imessage'"
            )
            if (at := when(since)) is not None
        }
        source = con.execute("SELECT state, collector FROM sources WHERE id='imessage'").fetchone()
        run = (
            source
            and con.execute(
                "SELECT last_ok, alarm FROM collectors WHERE name=?", (source[1],)
            ).fetchone()
        )
        got = con.execute("SELECT value FROM hub_state WHERE key=?", (imessage.HUB_KEY,)).fetchone()
    finally:
        con.close()
    code, _, at = (got[0] if got else "").partition(" ")
    print(f"  source: {source[0] if source else 'never connected'}; chats ticked: {len(ticked)}")
    print(f"  last time the hub asked for Messages: {said(when(at)) if at else 'never'}"
          f"{'' if not code else ' -> ' + ('it could read it' if code == 'ok' else WHY.get(code, code))}")  # fmt: skip
    if run:
        print(f"  last complete pass: {said(when(run[0]))}; alarm: {'YES' if run[1] else 'no'}")
    else:
        print("  last complete pass: none (passes run only while connected and sorting is not off)")
    on = bool(source and source[0] == "on")
    return ticked if on else {}, code in WELL and not (run and run[1])


def reader_side(folder: str, ticked: dict[str, datetime], n: int) -> bool:
    print("The Messages reader:")
    try:
        got = asyncio.run(imessage.check(folder, ticked, n))
    except SourceError as e:
        print(f"  answers: no, {WHY.get(e.code, e.code)}")
        return False
    old = got.version < imessage.READER_VERSION
    print(f"  answers: yes; version {got.version}"
          f"{f' (OLD: the hub expects {imessage.READER_VERSION}, install it again)' if old else ''}")  # fmt: skip
    if got.db != "ok":
        print(f"  may read Messages: no, {WHY.get(got.db, got.db)}")
        return False
    print("  may read Messages: yes")
    print(f"  chats: {got.chats}; newest message: {said(got.newest)}")
    if got.allowed < 0:
        print("  its list of allowed chats: missing or not root's alone, so it gives no message")
    else:
        print(f"  its list of allowed chats: {got.allowed}")
    if not ticked or got.allowed <= 0:
        print("  no chat is ticked, connected and allowed: no message was read")
    else:
        print(f"  newest {got.read} messages of the ticked chats since they were ticked: {got.plain} with plain text,"
              f" {got.body} read from attributedBody, {got.attached} only an attachment, {got.unread} not readable")  # fmt: skip
    return not old


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    settings = Settings()
    ap.add_argument("--hub-db", default=settings.db_path, help="the hub's database")
    ap.add_argument("--reader", default=settings.messages_reader, help="the reader's folder")
    ap.add_argument("-n", type=int, default=200, help="newest messages of ticked chats to try")
    a = ap.parse_args(argv)
    try:
        ticked, hub_well = hub_side(Path(a.hub_db).expanduser())
    except sqlite3.Error:
        print("  the hub database could not be read")
        ticked, hub_well = {}, False
    reader_well = reader_side(a.reader, ticked, max(1, min(a.n, 10_000)))
    return 0 if hub_well and reader_well else 1


if __name__ == "__main__":
    raise SystemExit(main())
