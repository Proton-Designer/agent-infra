"""A made-up Google (mailbox and calendars, page by page, with its ways to fail), the real store and sender, a fake phone."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hub.collectors.config import Config
from hub.collectors.google import GoogleError, Which
from hub.collectors.loop import Collectors
from hub.db.conn import Database
from hub.items import store
from hub.items.sender import Config as SenderConfig
from hub.items.sender import Sender
from tests.items.conftest import TZ, FakePush, db, local, quiet_hours

__all__ = ["db", "quiet_hours"]  # fixtures

AIRLINE = "Harbor Air <trips@harborair.example>"
FRIEND = "Robin <robin@bluekite.example>"
STRANGER = "Sam <sam@newcomer.example>"
MARK = "zanzibar"  # a word that must turn up nowhere


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def auth(domain: str, dkim: str = "pass", dmarc: str = "pass") -> str:
    return (
        f"mx.google.com; dkim={dkim} header.i=@{domain} header.s=s1 header.b=abc;"
        f" spf=pass (google.com: domain of x@{domain} designates 192.0.2.1 as permitted sender) smtp.mailfrom=x@{domain};"
        f" dmarc={dmarc} (p=NONE sp=NONE dis=NONE) header.from={domain}"
    )


def mail(
    subject: str,
    sender: str = AIRLINE,
    *,
    body: str = "",
    html: str = "",
    ics: str = "",
    labels: tuple[str, ...] = ("INBOX", "UNREAD"),
    auth_results: str | None = "",
    to: str = "me@example.test",
    message_id: str = "",
    **headers: str,
) -> dict[str, Any]:
    """One message as the Gmail API gives it; id and date are set when it is delivered. `headers`: List_Id="..."."""
    domain = sender.rpartition("@")[2].rstrip(">")
    found = (
        [] if auth_results is None else [("Authentication-Results", auth_results or auth(domain))]
    )
    found += [
        ("Received", f"from mail.{domain} by mx.google.com with ESMTPS id g1"),
        ("From", sender),
        ("To", to),
        ("Subject", subject),
        *([("Message-ID", message_id)] if message_id else []),
        *((k.replace("_", "-"), v) for k, v in headers.items()),
    ]
    kinds = (("text/plain", body), ("text/html", html), ("text/calendar", ics))
    parts = [{"mimeType": kind, "body": {"data": b64(text)}} for kind, text in kinds if text]
    return {
        "labelIds": list(labels),
        "snippet": body[:50],
        "payload": {"headers": [{"name": k, "value": v} for k, v in found], "parts": parts},
    }


def event(
    event_id: str, start: datetime, title: str = "Blue Kite call", minutes: int = 30, **more: Any
) -> dict[str, Any]:
    def at(t: datetime) -> dict[str, str]:
        return {"dateTime": t.astimezone(ZoneInfo(TZ)).isoformat(), "timeZone": TZ}

    return {
        "id": event_id,
        "status": "confirmed",
        "iCalUID": f"{event_id}@calendar.example",
        "summary": title,
        "start": at(start),
        "end": at(start + timedelta(minutes=minutes)),
        "updated": "2027-01-01T00:00:00.000Z",
        "organizer": {"email": "me@example.test", "self": True},
        "reminders": {"useDefault": True},
        "eventType": "default",
        **more,
    }


def move(e: dict[str, Any], start: datetime, updated: datetime) -> None:
    e.update(event(e["id"], start, updated=store.iso(updated)) | {"summary": e["summary"]})


@dataclass
class FakeGoogle:
    now: datetime
    box: list[tuple[int, dict[str, Any]]] = field(default_factory=list)  # (history id, message)
    calendars: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: {"primary": []})
    popup: bool = True
    history_id: int = 1000
    oldest_history: int = 0
    page_size: int = 3
    token: dict[Which, str] = field(
        default_factory=lambda: {"gmail": "g1", "calendar": "c1", "drive": "d1"}
    )
    # Drive: what changed, in order; the page token is a position in it
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    changed: list[dict[str, Any]] = field(default_factory=list)
    oldest_change: int = 0
    dead: set[str] = field(default_factory=set)  # tokens Google refuses
    fail: dict[str, GoogleError] = field(default_factory=dict)  # by method
    fail_page: int = 0  # `events` fails from this page on
    calls: list[str] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)  # messages read in full

    def deliver(self, message: dict[str, Any], at: datetime | None = None) -> str:
        self.history_id += 1
        at = at or self.now
        message = {
            **message,
            "id": f"m{self.history_id}",
            "threadId": "t",
            "internalDate": str(int(at.timestamp() * 1000)),
        }
        self.box.append((self.history_id, message))
        return message["id"]

    def _call(self, which: Which, what: str) -> None:
        self.calls.append(what)
        if self.token[which] in self.dead:
            raise GoogleError("signed_out", "invalid_grant", self.token[which])
        if what in self.fail:
            raise self.fail[what]

    def _page(self, rows: list[Any], page: str | None, key: str) -> dict[str, Any]:
        at = int(page or 0)
        out: dict[str, Any] = {key: rows[at : at + self.page_size]}
        if at + self.page_size < len(rows):
            out["nextPageToken"] = str(at + self.page_size)
        return out

    async def token_id(self, which: Which) -> str:
        return self.token[which]

    async def profile(self) -> dict[str, Any]:
        self._call("gmail", "profile")
        return {"historyId": str(self.history_id)}

    async def history(self, start: str, page: str | None) -> dict[str, Any]:
        self._call("gmail", "history")
        if int(start) < self.oldest_history:
            raise GoogleError("gone", "http_404")
        records = [
            {
                "id": str(h),
                "messagesAdded": [{"message": {"id": m["id"], "labelIds": m["labelIds"]}}],
            }
            for h, m in self.box
            if h > int(start)
        ]
        return {**self._page(records, page, "history"), "historyId": str(self.history_id)}

    async def messages(self, since: datetime, page: str | None) -> dict[str, Any]:
        self._call("gmail", "messages")
        ids = [
            {"id": m["id"]}
            for _, m in reversed(self.box)
            if int(m["internalDate"]) >= since.timestamp() * 1000
        ]
        return self._page(ids, page, "messages")

    async def message(self, message_id: str, full: bool) -> dict[str, Any]:
        self._call("gmail", "message")
        found = next((m for _, m in self.box if m["id"] == message_id), None)
        if found is None:
            raise GoogleError("gone", "http_404")
        if full:
            self.opened.append(message_id)
            return found
        return {**found, "payload": {"headers": found["payload"]["headers"]}}

    async def signed_in(self, which: Which) -> bool:
        return bool(self.token.get(which))

    # ---- Drive ---------------------------------------------------------------------------------
    def edit(self, file_id: str, at: datetime | None = None, **more: Any) -> dict[str, Any]:
        """A file as the Drive API gives it, changed now (or `at`); more: name=, mimeType=, trashed=, sharedWithMeTime= ..."""
        stamp = store.iso(at or self.now)
        known = self.files.get(file_id) or {
            "id": file_id,
            "name": f"File {file_id}",
            "mimeType": "application/vnd.google-apps.document",
            "createdTime": stamp,
            "lastModifyingUser": {"emailAddress": "robin@bluekite.example", "displayName": "Robin"},
        }
        file = {**known, "modifiedTime": stamp, **more}
        self.files[file_id] = file
        self.changed.append({"fileId": file_id, "removed": False, "file": dict(file)})
        return file

    async def start_page_token(self) -> str:
        self._call("drive", "start_page_token")
        return str(len(self.changed))

    async def changes(self, page_token: str) -> dict[str, Any]:
        self._call("drive", "changes")
        at = int(page_token)
        if at < self.oldest_change:
            raise GoogleError("gone", "http_404")
        out: dict[str, Any] = {"changes": self.changed[at : at + self.page_size]}
        if at + self.page_size < len(self.changed):
            out["nextPageToken"] = str(at + self.page_size)
        else:
            out["newStartPageToken"] = str(len(self.changed))
        return out

    async def file(self, file_id: str) -> dict[str, Any]:
        self._call("drive", "file")
        if file_id not in self.files:
            raise GoogleError("gone", "http_404")
        return self.files[file_id]

    async def export(self, file_id: str, limit: int) -> str:
        self._call("drive", "export")
        self.opened.append(file_id)
        return self.texts.get(file_id, "")[:limit]

    async def download(self, file_id: str, limit: int) -> str:
        self._call("drive", "download")
        self.opened.append(file_id)
        return self.texts.get(file_id, "")[:limit]

    async def events(
        self, calendar_id: str, since: datetime, until: datetime, page: str | None
    ) -> dict[str, Any]:
        self._call("calendar", "events")
        if self.fail_page and int(page or 0) >= (self.fail_page - 1) * self.page_size:
            raise GoogleError("transient", "http_500")

        def when(at: dict[str, str]) -> datetime:
            if "date" in at:
                return datetime.fromisoformat(at["date"]).replace(tzinfo=ZoneInfo(TZ))
            return datetime.fromisoformat(at["dateTime"])

        rows = [
            e
            for e in self.calendars[calendar_id]
            if e["status"] != "cancelled" and when(e["end"]) > since and when(e["start"]) < until
        ]
        default = [{"method": "popup", "minutes": 10}] if self.popup else []
        return {**self._page(rows, page, "items"), "defaultReminders": default}

    async def event(self, calendar_id: str, event_id: str) -> dict[str, Any]:
        self._call("calendar", "event")
        for e in self.calendars[calendar_id]:
            if e["id"] == event_id:
                return e
        raise GoogleError("gone", "http_404")


@dataclass
class World:
    db: Database
    google: FakeGoogle
    push: FakePush
    collectors: Collectors
    now: datetime

    @property
    def events(self) -> list[dict[str, Any]]:
        return self.google.calendars["primary"]

    @events.setter
    def events(self, value: list[dict[str, Any]]) -> None:
        self.google.calendars["primary"] = value

    async def look_far(self) -> None:
        """The next calendar pass is one over 30 days."""
        async with self.db.write() as c:
            await c.execute("UPDATE collectors SET cursor=NULL WHERE name='calendar'")

    async def set(self, key: str, value: Any) -> None:
        text = value if isinstance(value, str) else json.dumps(value)
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,'','test')"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, text),
            )

    async def turn(self) -> None:
        self.push.advance(self.now)
        self.google.now = self.now
        await self.collectors.turn(self.now)

    async def run(self, until: datetime, step: timedelta = timedelta(seconds=30)) -> None:
        while self.now < until:
            await self.turn()
            self.now = min(self.now + step, until)
            self.google.now = self.now
        self.push.advance(self.now)

    async def items(self) -> list[Any]:
        return await self.db.fetchall(
            "SELECT * FROM items WHERE kind != 'system' ORDER BY created_at, id"
        )

    def told(self) -> list[str]:
        return [text for _, push_id, text in self.push.phone if push_id != "hub-quiet"]

    async def counted(self) -> int:
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key='collect_people'")
        return json.loads(row["value"])["n"] if row else 0

    async def dump(self) -> str:
        """Every table of the database, as text."""
        out = []
        for t in await self.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'"):
            rows = await self.db.fetchall(f'SELECT * FROM "{t["name"]}"')
            out += [f"{t['name']} {tuple(r)}" for r in rows]
        return "\n".join(out)


def make_world(db: Database, now: datetime, *, mode: str = "on", **cfg: Any) -> World:
    google, push = FakeGoogle(now), FakePush(now)
    sender = Sender(db, push, SenderConfig(mode="on", tz=TZ))
    config = Config(gmail_mode=mode, calendar_mode=mode, tz=TZ, hub_mail="hub@example.test", **cfg)
    return World(db, google, push, Collectors(db, sender, lambda: google, config), now)


@pytest.fixture
async def world(db) -> AsyncIterator[World]:
    """10:00 on a winter Wednesday, everything on and one quiet first turn behind it. Travel mails may be opened."""
    w = make_world(db, local(10), open_matched_mail=True)
    await w.turn()
    w.now = w.google.now = local(10, 1)
    yield w
