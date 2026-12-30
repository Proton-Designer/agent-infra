"""Google Drive, read only: the changes since the page token in `collectors.cursor`.

One pointer per file and burst of edits (`queue.burst`): the thread is the file, the outside id the file and when the burst
began. Left out: folders, what is in the trash or no longer reachable, edits by the hub's own service account, and anything
whose newest time is before the source began to be read.

`fetch` reads the text of Google Docs and plain text files only, capped, in memory. Of every other file: its name and type."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from hub.collectors.config import Config
from hub.collectors.google import Google, GoogleError
from hub.db.conn import Database
from hub.items import store
from hub.items.store import iso, when
from hub.sources import hand as handing
from hub.sources import queue
from hub.sources.base import Message, Pointer
from hub.sources.text import MAX_TEXT, line, plain

log = logging.getLogger("hub.sources")

BURST = timedelta(minutes=5)  # edits closer than this to one another are one piece of news
PAGES = 20  # of 100 changes a pass; what is left waits for the next
FOLDER = "application/vnd.google-apps.folder"
DOC = "application/vnd.google-apps.document"
_LOST = ("http_400",)  # besides 404 and 410: how Google may refuse an old page token


async def run_once(db: Database, google: Google, now: datetime, cfg: Config, *, name: str) -> None:
    """One pass. Every page moves the cursor in the transaction that queued its files. Raises GoogleError."""
    row = await db.fetchone(
        "SELECT on_since, last_ok, cursor FROM collectors WHERE name=?", (name,)
    )
    if row is None or row["on_since"] is None:
        return
    hand = await handing.begin(db, name, cfg)
    if hand is None:
        return
    cursor = row["cursor"] if row["last_ok"] else None
    if not cursor:  # first switch-on: from now on
        await _from_now(db, google, hand, now)
        return
    for _ in range(PAGES):
        if await handing.stopped(db, hand):
            return
        try:
            got = await google.changes(cursor)
        except GoogleError as e:
            if e.kind != "gone" and str(e) not in _LOST:
                raise
            log.warning("drive: the page token is no longer taken (%s): starting again at now", e)
            await _from_now(db, google, hand, now)
            return
        last = got.get("newStartPageToken")
        cursor = str(last or got["nextPageToken"])
        async with db.write() as c:
            if await handing.stopped(db, hand):
                return
            for change in got.get("changes", []):
                try:
                    found = _pointer(change, hand.source_id, hand.since, cfg)
                except Exception as e:  # noqa: BLE001  one odd change must not hold the cursor on its page for good
                    log.error("drive: a change could not be read: %s", type(e).__name__)
                    continue
                if found and hand.source_id:
                    await queue.burst(c, found, now, BURST)
            await c.execute(
                "UPDATE collectors SET cursor=? WHERE name=? AND on_since IS NOT NULL",
                (cursor, name),
            )
            if last:
                await store.collector_ok(c, name, now, cursor)
        if last:
            return


async def _from_now(db: Database, google: Google, hand: handing.Hand, now: datetime) -> None:
    token = await google.start_page_token()
    async with db.write() as c:
        if not await handing.stopped(db, hand):
            await store.collector_ok(c, hand.name, now, token)


def _pointer(change: dict[str, Any], source_id: str, since: str, cfg: Config) -> Pointer | None:
    file = change.get("file")
    if change.get("removed") or not file or file.get("trashed") or file.get("mimeType") == FOLDER:
        return None
    who = str((file.get("lastModifyingUser") or {}).get("emailAddress") or "").lower()
    if who and who in cfg.drive_own:
        return None
    times = [
        t
        for k in ("modifiedTime", "sharedWithMeTime", "createdTime")
        if (t := when(file.get(k))) is not None
    ]
    if not times or iso(max(times)) < since:
        return None
    at = max(times)
    file_id = str(change.get("fileId") or file["id"])
    return Pointer(source_id, f"{file_id}@{iso(at)}", file_id, at)


class Drive:
    def __init__(self, source_id: str, name: str, google: Google, cfg: Config) -> None:
        self.source_id, self.name, self.google, self.cfg = source_id, name, google, cfg

    async def poll(self, db: Database, now: datetime) -> None:
        await run_once(db, self.google, now, self.cfg, name=self.name)

    async def read(self, pointer: Pointer) -> Message | None:
        file = await self.google.file(pointer.thread_id)
        if file.get("trashed") or file.get("mimeType") == FOLDER:
            return None
        kind = str(file.get("mimeType") or "")
        who = file.get("lastModifyingUser") or {}
        text = ""
        try:
            if kind == DOC:
                text = await self.google.export(pointer.thread_id, MAX_TEXT)
            elif kind == "text/plain" and int(file.get("size") or 0) > 0:
                text = await self.google.download(pointer.thread_id, MAX_TEXT)
        except GoogleError as e:  # too large, or he may see it but not copy it
            if e.kind != "transient":
                raise
            log.warning("drive: a file's text could not be read (%s)", e)
        if kind not in (DOC, "text/plain"):
            text = f"A file of type {kind}."
        return Message(
            self.source_id,
            pointer.outside_id,
            pointer.thread_id,
            pointer.arrived_at,
            line(str(who.get("displayName") or who.get("emailAddress") or "")),
            line(str(file.get("name") or "")),
            plain(text),
            bool(who.get("me")),
        )

    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]:
        from hub.sources.registry import fetch_each  # registry imports this module

        return await fetch_each(self.name, pointers, self.read)
