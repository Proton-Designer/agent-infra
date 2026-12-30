"""One account's calendars as a source. They are read by hub/collectors/calendar.py; here are the words of an event again,
when it is sorted."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from hub.bridges.mailtext import html_to_text
from hub.collectors import calendar
from hub.collectors.config import Config
from hub.collectors.google import Google
from hub.db.conn import Database
from hub.sources.base import Message, Pointer
from hub.sources.text import line, plain


class Calendar:
    def __init__(self, source_id: str, name: str, google: Google, cfg: Config) -> None:
        self.source_id, self.name, self.google, self.cfg = source_id, name, google, cfg

    async def poll(self, db: Database, now: datetime) -> None:
        await calendar.run_once(db, None, self.google, now, self.cfg, name=self.name, items=False)

    def _calendar_of(self, key: str) -> str | None:
        """The board writes a hash instead of an address."""
        key = key.removeprefix(f"{self.name}/")
        for calendar_id in self.cfg.calendars:
            hashed = "c" + hashlib.sha256(calendar_id.encode()).hexdigest()[:16]
            if key == (hashed if "@" in calendar_id else calendar_id):
                return calendar_id
        return None

    async def read(self, pointer: Pointer) -> Message | None:
        key, _, event_id = pointer.outside_id.partition("@")[0].rpartition("/")
        calendar_id = self._calendar_of(key)
        if calendar_id is None:  # taken off the list of calendars since
            return None
        event: dict[str, Any] = await self.google.event(calendar_id, event_id)
        if event.get("status") == "cancelled":
            return None
        organizer = event.get("organizer") or {}
        start, end = event.get("start") or {}, event.get("end") or {}
        text = "\n".join(
            [
                f"Starts: {start.get('dateTime') or start.get('date') or ''}",
                f"Ends: {end.get('dateTime') or end.get('date') or ''}",
                *(["Repeats."] if event.get("recurrence") else []),
                f"Where: {event.get('location') or ''}",
                html_to_text(str(event.get("description") or "")[:50_000]),
            ]
        )
        return Message(
            self.source_id,
            pointer.outside_id,
            pointer.thread_id,
            pointer.arrived_at,
            line(str(organizer.get("displayName") or organizer.get("email") or "")),
            line(str(event.get("summary") or "")),
            plain(text),
            bool(organizer.get("self")),
        )

    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]:
        from hub.sources.registry import fetch_each  # registry imports this module

        return await fetch_each(self.name, pointers, self.read)
