"""One mailbox as a source. It is read by hub/collectors/gmail.py (one reading for the board and the sorter); here is what
that pass cannot do: the words again, when a mail is sorted. In memory only."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from hub.bridges.gmail import GmailMessage, _walk
from hub.bridges.mailtext import html_to_text
from hub.collectors import gmail, rules
from hub.collectors.config import Config
from hub.collectors.google import Google
from hub.db.conn import Database
from hub.sources.base import Message, Pointer
from hub.sources.text import line, plain


class Gmail:
    def __init__(self, source_id: str, name: str, google: Google, cfg: Config) -> None:
        self.source_id, self.name, self.google, self.cfg = source_id, name, google, cfg

    async def poll(self, db: Database, now: datetime) -> None:
        await gmail.run_once(db, None, self.google, now, self.cfg, name=self.name, items=False)

    async def read(self, pointer: Pointer) -> Message | None:
        raw = await self.google.message(pointer.outside_id, True)
        payload: dict[str, Any] = raw.get("payload") or {}
        m = GmailMessage(
            raw["id"],
            raw.get("threadId", ""),
            [(h["name"], h["value"]) for h in payload.get("headers", [])],
            internal_date_ms=int(raw.get("internalDate", 0)),
            extra={"labels": raw.get("labelIds", [])},
        )
        labels = rules.labels(m)
        # moved to spam or the trash since it was queued, or a mail that must never be handed on
        if rules.ignored(labels) or rules.judge(m, rules.Lists(), self.cfg.hub_mail).what in (
            "security",
            "own",
        ):
            return None
        parts: dict[str, str] = {}
        try:
            _walk(payload, parts)
        except ValueError:  # not base64: the error would quote it
            parts = {}
        html = re.sub(r"(?i)</t[dh]>", " ", parts.get("text/html", ""))
        text = parts.get("text/plain") or html_to_text(html)
        return Message(
            self.source_id,
            pointer.outside_id,
            pointer.thread_id,
            pointer.arrived_at,
            line((m.header("From") or [""])[0]),
            line(rules.subject_of(m)),
            plain(text),
            "SENT" in labels,
        )

    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]:
        from hub.sources.registry import fetch_each  # registry imports this module

        return await fetch_each(self.name, pointers, self.read)
