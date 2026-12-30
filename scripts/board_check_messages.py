#!/usr/bin/env python3
"""Read-only proof for Board part E (docs/board/MINI-SETUP.md). Prints numbers and dates, never a name, a number, an address
or a word of a message.

    uv run python scripts/board_check_messages.py --hub-db "$DB" [--messages PATH] [-n 200]

IT PROVES THE PERMISSION OF THE PROGRAM THAT RUNS IT, which on macOS is the Terminal (or ssh) you type it in. The hub is another
program, started by launchd, with a permission of its own: what the HUB last got is printed under "the hub's own answer", read
from hub.db. Exit 0 when both are well."""

from __future__ import annotations

import argparse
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
    "no_access": "no permission (Full Disk Access)",
    "no_database": "there is no such file",
    "locked": "it was locked: run it again",
}


def said(at: datetime | None) -> str:
    return f"{at.astimezone(ZoneInfo('America/Chicago')):%Y-%m-%d %H:%M} Chicago" if at else "none"


def hub_side(path: Path) -> tuple[dict[str, datetime], bool]:
    """Prints what the hub last got. Returns the ticked chats and whether the hub is well."""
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
    print(f"  last time the hub opened Messages: {said(when(at)) if at else 'never'}"
          f"{'' if not code else ' -> ' + ('it could read it' if code == 'ok' else WHY.get(code, code))}")  # fmt: skip
    if run:
        print(f"  last complete pass: {said(when(run[0]))}; alarm: {'YES' if run[1] else 'no'}")
    else:
        print("  last complete pass: none (passes run only while connected and sorting is not off)")
    return ticked, code == "ok" and not (run and run[1])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    settings = Settings()
    ap.add_argument("--hub-db", default=settings.db_path, help="the hub's database")
    ap.add_argument("--messages", default=settings.imessage_db, help="Apple's chat.db")
    ap.add_argument("-n", type=int, default=200, help="newest messages of ticked chats to try")
    a = ap.parse_args(argv)
    try:
        ticked, hub_well = hub_side(Path(a.hub_db).expanduser())
    except sqlite3.Error:
        print("  the hub database could not be read")
        ticked, hub_well = {}, False
    print("This program (its own permission, NOT the hub's):")
    try:
        got = imessage.check(a.messages, ticked, max(1, min(a.n, 10_000)))
    except SourceError as e:
        print(f"  opens Messages: no, {WHY.get(e.code, e.code)}")
        return 1
    print("  opens Messages: yes")
    print(f"  chats: {got.chats}; newest message: {said(got.newest)}")
    if not ticked:
        print("  no chat is ticked: no message was read")
    else:
        print(f"  newest {got.read} messages of the ticked chats since they were ticked: {got.plain} with plain text,"
              f" {got.body} read from attributedBody, {got.attached} only an attachment, {got.unread} not readable")  # fmt: skip
    return 0 if hub_well else 1


if __name__ == "__main__":
    raise SystemExit(main())
