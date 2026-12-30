"""The sources there are, the Google account each one uses, and how one is built.

The list is what Settings shows. A source has a row in `sources` only once Ayman connected or disconnected it; before that
nothing is written. The present mail and calendar collectors (`mail`, `calendar` in the table `collectors`) are Personal Gmail
and Google Calendar; every other one is `<kind>:<source id>`."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from hub.collectors import calendar as calendar_collector
from hub.collectors import gmail as gmail_collector
from hub.collectors.config import Config
from hub.collectors.google import Google, GoogleError, Which
from hub.db.conn import Database
from hub.sources import hand as handing
from hub.sources.base import ErrorKind, Message, Pointer, Source, SourceError
from hub.sources.calendar import Calendar
from hub.sources.drive import Drive
from hub.sources.gmail import Gmail
from hub.sources.imessage import IMessage

log = logging.getLogger("hub.sources")

PERSONAL = "personal"  # the account the present collectors use
GOOGLE: tuple[Which, ...] = ("gmail", "calendar", "drive")


@dataclass(frozen=True)
class Entry:
    id: str
    kind: str  # "" = not planned yet
    account: str
    label: str
    does: str
    group: str
    needs: str = ""  # why it cannot be connected

    @property
    def collector(self) -> str:
        if self.account == PERSONAL and self.kind == "gmail":
            return gmail_collector.NAME
        if self.account == PERSONAL and self.kind == "calendar":
            return calendar_collector.NAME
        return f"{self.kind}:{self.id}"


CATALOGUE = (
    Entry("gmail-personal", "gmail", PERSONAL, "Personal Gmail", "New mail in your own account.", "Email"),
    Entry("gmail-business", "gmail", "business", "Business Gmail", "New mail in your Google Workspace account.", "Email"),
    Entry("calendar", "calendar", PERSONAL, "Google Calendar", "Calls, flights and changes to them.", "Calendar and files"),
    Entry("drive", "drive", PERSONAL, "Google Drive", "New files, files shared with you, and edits.", "Calendar and files"),
    Entry("imessage", "imessage", "", "iMessage group chats", "Only the chats you choose.", "Messages"),
    Entry("school-outlook", "", "", "School Outlook", "Your school has to allow it first.", "Later"),
    Entry("work-outlook", "", "", "Work Outlook", "Your company has to allow it first.", "Later"),
    Entry("instagram", "", "", "Instagram group chats", "Instagram doesn\u2019t offer a way to read these yet.", "Later"),
)  # fmt: skip
BY_ID = {e.id: e for e in CATALOGUE}


def keychain_item(kind: str, account: str) -> str:
    name = f"agent-hub-collect-{kind}"
    return name if account == PERSONAL else f"{name}-{account}"


class Accounts:
    """One Google client per stored sign-in, made when first asked for. `present` is the one of the present collectors (their
    Keychain names come from the settings)."""

    def __init__(
        self,
        present: Callable[[], Google],
        other: Callable[[Which, str], Google] | None = None,
    ) -> None:
        self._present, self._other = present, other or _real
        self._made: dict[str, Google] = {}

    def of(self, kind: str, account: str) -> Google:
        which = cast(Which, kind)
        if account == PERSONAL and kind in ("gmail", "calendar"):
            key, make = "", self._present
        else:
            item = keychain_item(kind, account)
            key, make = item, lambda: self._other(which, item)
        if key not in self._made:
            self._made[key] = make()
        return self._made[key]


def _real(which: Which, item: str) -> Google:
    from hub.collectors.google import RealGoogle

    return RealGoogle({which: item})


def build(db: Database, row: Any, accounts: Accounts, cfg: Config) -> Source:
    """The source of one row of `sources`."""
    if row["kind"] == "imessage":  # no Google account: the file on the Mini
        return _WhileOn(db, row["collector"], IMessage(db, row["id"], row["collector"], cfg))
    kinds: dict[str, type[Gmail | Calendar | Drive]] = {
        "gmail": Gmail,
        "calendar": Calendar,
        "drive": Drive,
    }
    made = kinds.get(row["kind"])
    if made is None:
        raise SourceError("gone", "no_reader")
    google = accounts.of(row["kind"], row["account"])
    return _WhileOn(db, row["collector"], made(row["id"], row["collector"], google, cfg))


class _WhileOn:
    """A source that is on, and only while it is: Disconnect stops reading at once. `fetch` of one that was disconnected, also
    while it was under way, gives nothing but SourceError("transient", "disconnected")."""

    def __init__(self, db: Database, name: str, inner: Source) -> None:
        self.db, self.name, self.inner = db, name, inner

    async def _hand(self) -> handing.Hand:
        hand = await handing.begin(self.db, self.name, Config())
        if hand is None or hand.mark is None:
            raise SourceError("transient", "disconnected")
        return hand

    async def poll(self, db: Database, now: datetime) -> None:
        try:
            await self.inner.poll(db, now)
        except GoogleError as e:
            raise SourceError(cast(ErrorKind, e.kind), str(e)) from None

    async def fetch(self, pointers: Sequence[Pointer]) -> list[Message]:
        hand = await self._hand()
        got = await self.inner.fetch(pointers)
        if await handing.stopped(self.db, hand):
            raise SourceError("transient", "disconnected")
        return got


class Sources:
    """What part D holds: `source = await sources.build(db, pointer.source_id)`, then `source.fetch(pointers)`."""

    def __init__(self, accounts: Accounts, cfg: Config) -> None:
        self.accounts, self.cfg = accounts, cfg

    async def build(self, db: Database, source_id: str) -> Source:
        row = await db.fetchone("SELECT * FROM sources WHERE id=? AND state='on'", (source_id,))
        if row is None:
            raise SourceError("transient", "disconnected")
        return build(db, row, self.accounts, self.cfg)


async def fetch_each(
    name: str,
    pointers: Sequence[Pointer],
    read: Callable[[Pointer], Awaitable[Message | None]],
) -> list[Message]:
    out = []
    for p in pointers:
        try:
            got = await read(p)
        except GoogleError as e:
            if e.kind == "gone":  # deleted meanwhile
                continue
            raise SourceError(cast(ErrorKind, e.kind), str(e)) from None
        except Exception as e:  # noqa: BLE001  one odd thing must not hold up the others; its words are in no log
            log.error("%s: one thing could not be read: %s", name, type(e).__name__)
            got = Message(p.source_id, p.outside_id, p.thread_id, p.arrived_at, "", "", "", unreadable=True)  # fmt: skip
        if got is not None:
            out.append(got)
    return out
