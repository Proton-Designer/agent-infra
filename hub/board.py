"""Brain + Board: where the parts meet (hub/facts, hub/items, hub/owners, hub/collectors, hub/trust). Nothing here decides anything.

`build` makes the parts from the settings; `Board.start` runs their loops. Every part has its own mode (`off | shadow | on`, off by
default, hub_state overrides without a restart), so the loops always run and do nothing while their part is off:

  every 20 s   trust sweep, facts sweep (what time has changed, what he says on the hub), his replies
  every 30 s   collectors (Gmail, calendar), then the sender; owners
  8:00, 18:00  what the facts part has to say joins the board's one digest: the sender asks for it right before it looks
  every 30 s   the sorter: what the sources brought, one Claude session at a time (hub/sorter)
  03:30        cleanup

His replies. In any message of his own on the hub, on a line of its own, with the number a digest or notice gave:
  undo ABC123 | ABC123 yes / no / a name / a date | ABC123 got it / duplicate / wrong | ABC123 done | stop alerts | resume alerts
Taps (money, permissions, accounts ...) are never answered this way: only in the console (hub/trust)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from functools import partial
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from brain.config import BrainSettings
from hub import alive, clockguard
from hub.auth.deps import AuthContext
from hub.collectors import loop as collectors
from hub.collectors.config import Config as CollectorConfig
from hub.collectors.google import Google, RealGoogle, Which
from hub.config import Settings
from hub.db.conn import Database
from hub.delivery.wake import NtfyPush, WakePolicy
from hub.domains import service as domains
from hub.facts import digest, nightly, service, watch
from hub.facts.words import own_words
from hub.items import plan, store
from hub.items.plan import Notice
from hub.items.push import Push
from hub.items.sender import Config as SenderConfig
from hub.items.sender import Sender
from hub.messages import system_posts
from hub.owners.service import Owners, short
from hub.projects import service as projects
from hub.rooms.errors import HubError
from hub.sorter import ports as sorter_ports
from hub.sorter import service as sorter
from hub.sources import queue as sort_queue
from hub.sources import service as sources_service
from hub.sources.registry import Accounts, Sources
from hub.trust import service as trust

log = logging.getLogger("hub.board")

REPLIES_KEY, DIGEST_KEY, NIGHT_KEY = "board_replies_cursor", "board_facts_digest", "board_nightly"
NIGHT = time(3, 30)
FACTS_ITEM = ("system", "facts-digest")
_UNDO = re.compile(r"undo:?\s+#?([0-9a-z]{6})\W*", re.I)
_NUMBERED = re.compile(r"(?:question\s+)?#?([0-9a-z]{6})\s*[:,-]?\s+(\S.{0,200})", re.I)
_BUTTONS = {"got it": "got_it", "duplicate": "duplicate", "wrong": "wrong"}
_DONE = re.compile(
    r"(?:is\s+)?(?:done|handled|dealt with|i did it|i(?:'ve| have) done it)\W*", re.I
)
# his own authenticated message stands for his session: the hub stamped its sender (docs/20 section 9)
HIM = AuthContext(system_posts.OWNER, "human", "owner", "permanent", None, frozenset(), "message")


@dataclass
class Board:
    db: Database
    sender: Sender
    owners: Owners
    facts: service.Config
    collect: CollectorConfig
    google: Callable[[], Google]
    accounts: Accounts
    sorting: sorter.Sorting
    notifier: Any = None
    _tasks: list[asyncio.Task[None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.sender.before_digest = self.say_facts

    @property
    def sources(self) -> Sources:
        """What the sorter fetches words through (hub/sources)."""
        return Sources(self.accounts, self.collect)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.facts.tz)

    # ---- loops ---------------------------------------------------------------------------------
    def start(self) -> None:
        self._tasks = [
            alive.start("check for outside text", 600, trust.loop(self.db)),
            alive.start("facts", 600, watch.loop(self.db, self.facts)),
            alive.start(  # a first full reading of mail and calendar takes minutes
                "reminders",
                1800,
                collectors.loop(
                    self.db, self.sender, self.google, self.collect, accounts=self.accounts
                ),
            ),
            alive.start("your answers and owners", 600, _every(30, self.turn)),
            alive.start(
                "sorting", 1800, sorter.loop(self.sorting)
            ),  # a turn may be several sessions
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        # one that had died raises here: the others and the database still have to be closed
        for died in await asyncio.gather(*self._tasks, return_exceptions=True):
            if isinstance(died, Exception):
                log.error("board: a loop had died: %s", type(died).__name__)
        self._tasks = []

    async def turn(self, now: datetime) -> None:
        well = True
        for step in (self.replies, self.owners_turn, self.clean):
            try:
                await step(now)
            except Exception:  # one part that fails must not stop the others
                log.exception("board: %s failed", step.__name__)
                well = False
        if well:
            alive.beat()

    async def owners_turn(self, now: datetime) -> None:
        await self.owners.tick(now, await self.owners.known_down(now))

    # ---- the facts part of the digest ------------------------------------------------------------
    async def say_facts(self, now: datetime) -> None:
        """Its lines go into the board's own queue for the digest of this hour: one push, not two. After "stop alerts" nothing is
        put there: it would count as asked and told, and he would never see it."""
        if await service.mode(self.db, self.facts) != "on" or await self.sender.mode() != "on":
            return
        if await self.sender.stopped():
            return
        slot = digest.due(await self._when(DIGEST_KEY), now, self.tz)
        if slot is None:
            return
        built = await digest.build(self.db, now, self.tz)
        async with self.db.write() as c:
            await service.put_state(c, DIGEST_KEY, service.iso(slot), now)
            if built is not None:
                seen = store.Seen(kind="system", aliases=(FACTS_ITEM,), seen_at=now)
                item_id = (await store.upsert(c, seen, now)).item_id
                assert item_id is not None  # the hub's own items are never purged
                await self.sender.put(
                    c,
                    item_id,
                    Notice(
                        "facts",
                        service.iso(slot),
                        built.text,
                        "digest",
                        False,
                        now,
                        now + plan.KEEP,
                    ),
                    now,
                )
        if built is not None:
            await digest.mark_shown(self.db, built, now)

    # ---- the night -------------------------------------------------------------------------------
    async def clean(self, now: datetime) -> None:
        """Once a night. The board's own rows also while facts are off: switched-off parts must not keep old rows for ever."""
        local = now.astimezone(self.tz)
        night = datetime.combine(local.date(), NIGHT, self.tz).astimezone(UTC)
        done = await self._when(NIGHT_KEY)
        if now < night or (done is not None and done >= night):
            return
        if (
            await clockguard.holds()
        ):  # the night's work throws away by age: it waits, and is done later
            return
        purge = partial(store.purge, tell=self.sender.idle)
        facts_on = await service.mode(self.db, self.facts) == "on"
        kept = "SELECT 1 FROM items UNION ALL SELECT 1 FROM item_tombstones LIMIT 1"
        if not facts_on and await self.db.fetchone(kept) is None:
            return  # nothing of these parts has ever run: a hub without them writes nothing
        if facts_on:
            counts = await nightly.run(self.db, now, self.tz, purge)
            log.info("board: nightly %s", counts)
        else:
            async with self.db.write() as c:
                await purge(c, now)
        async with self.db.write() as c:
            await service.put_state(c, NIGHT_KEY, service.iso(now), now)

    # ---- what he answers ---------------------------------------------------------------------------
    async def replies(self, now: datetime) -> None:
        """Reads only messages the hub stamped as his. A number that fits nothing is left alone, without a word."""
        if await service.mode(self.db, self.facts) != "on" and await self.sender.mode() != "on":
            # what he writes meanwhile is no answer to anything later
            if await self.db.fetchone("SELECT 1 FROM hub_state WHERE key=?", (REPLIES_KEY,)):
                async with self.db.write() as c:
                    await c.execute("DELETE FROM hub_state WHERE key=?", (REPLIES_KEY,))
            return
        newest = await self.db.fetchone("SELECT COALESCE(MAX(seq),0) AS seq FROM messages")
        kept = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (REPLIES_KEY,))
        assert newest is not None  # an aggregate always returns a row
        rows = []
        if (
            kept is not None
        ):  # the first run starts at the newest message: nothing old is taken as an answer
            rows = await self.db.fetchall(
                "SELECT m.seq, m.id, m.body FROM messages m JOIN agents a ON a.id=m.sender_id WHERE m.seq > ?"
                " AND m.seq <= ? AND m.sender_id=? AND a.kind='human' AND m.kind='text' ORDER BY m.seq",
                (int(kept["value"]), newest["seq"], system_posts.OWNER),
            )
        for m in rows:
            for line in own_words(m["body"]).splitlines():
                try:
                    said = await self.reply(" ".join(line.split()), now)
                except HubError as e:
                    said = str(e.detail if isinstance(e.detail, str) else e.detail.get("message"))
                except Exception:
                    log.exception("board: an answer in message %s failed", m["id"])
                    said = "Something went wrong with your answer. Please send it again."
                if said:
                    await self._say(said, m["id"], now)
            await self._read_to(
                m["seq"], now
            )  # one by one: a fault later on does not answer these again
        if kept is None or int(kept["value"]) != newest["seq"]:
            await self._read_to(newest["seq"], now)

    async def _read_to(self, seq: int, now: datetime) -> None:
        async with self.db.write() as c:
            await service.put_state(c, REPLIES_KEY, str(seq), now)

    async def reply(self, line: str, now: datetime) -> str | None:
        """What was done, in one sentence, or None when the line is not an answer to the hub."""
        low = line.casefold().rstrip(".! ")
        if low == "stop alerts":
            left = await self.sender.stop(now)
            return "Stopped. Only critical news still comes." + (
                f" {left} already handed over could not be taken back yet; I keep trying." if left else ""
            )  # fmt: skip
        if low == "resume alerts":
            await self.sender.resume(now)
            return "Alerts are on again."
        facts_on = await service.mode(self.db, self.facts) == "on"
        if (m := _UNDO.fullmatch(line)) and facts_on:
            if not await self._has("fact_changes", m[1]):
                return None
            await service.undo(self.db, HIM, m[1].upper(), now, self.facts.tz)
            return "Undone."
        if not (m := _NUMBERED.fullmatch(line)):
            return None
        number, said = m[1].upper(), m[2].strip()
        if facts_on and await self._has("fact_questions", number, "AND closed_at IS NULL"):
            said = said.rstrip(".! ")  # "yes." is a yes
            out = await service.answer(self.db, HIM, number, said, now, self.facts.tz)
            return f"{out.result.capitalize()}: {out.why}."
        item = await self.owners.match_owner_reply(f"#{number}")
        if item is None:
            return None
        if button := _BUTTONS.get(said.casefold().rstrip(".! ")):
            await self.sender.ack(item, button, now)  # pyright: ignore[reportArgumentType]
            return f"Noted for {short(item)}."
        if _DONE.fullmatch(said):
            await self.owners.owner_acted(item, now)
            return f"{short(item)} is closed."
        return None

    async def _has(self, table: str, number: str, more: str = "") -> bool:
        row = await self.db.fetchone(
            f"SELECT 1 FROM {table} WHERE substr(id,-6)=? {more}",  # noqa: S608  names from this module
            (number.upper(),),
        )
        return row is not None

    async def _say(self, text: str, to: str, now: datetime) -> None:
        """In his own system DM, without a push: he is there."""
        async with self.db.write() as c:
            seq = await system_posts.dispatch_owner(
                c, text, {"alert": "board_reply", "to": to}, cls="report", subject=f"reply:{to}", at=service.iso(now),
            )  # fmt: skip
        await system_posts.published(self.notifier, system_posts.OWNER_ROOM, seq)

    async def _when(self, key: str) -> datetime | None:
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
        return datetime.fromisoformat(row["value"]) if row and row["value"] else None


async def _every(seconds: float, step: Callable[[datetime], Awaitable[None]]) -> None:
    while True:
        await asyncio.sleep(seconds)
        await step(datetime.now(UTC))


def build(
    settings: Settings,
    db: Database,
    notifier: Any,
    policy: WakePolicy,
    *,
    push: Push | None = None,
    google: Callable[[], Google] | None = None,
    account: Callable[[Which, str], Google] | None = None,
) -> Board:
    tz = settings.wake_timezone
    sender = Sender(
        db,
        push or NtfyPush(db, policy),
        SenderConfig(
            mode=settings.items_sender,
            tz=tz,
            titles=settings.items_push_titles,
            quiet_push=settings.deadman == "off",
        ),
        notifier=notifier,
    )
    google = google or (
        lambda: RealGoogle(
            {"gmail": settings.collect_gmail_item, "calendar": settings.collect_calendar_item}
        )
    )
    collect = CollectorConfig(
        gmail_mode=settings.collect_gmail,
        calendar_mode=settings.collect_calendar,
        open_matched_mail=settings.collect_open_mail,
        tz=tz,
        hub_mail=settings.email_ring_from,
        calendars=tuple(settings.collect_calendars) or ("primary",),
        sorter_mode=settings.sorter,
        sorter_accounts=tuple(settings.sorter_accounts),
        drive_own=_drive_own(settings.drive_own_accounts),
        messages_reader=settings.messages_reader,
        messages_wish=settings.messages_wish,
    )
    accounts = Accounts(google, account)
    sources_service.on_forget(sorter.forget_source)
    return Board(
        db=db,
        sender=sender,
        owners=Owners(
            db, sender, notifier=notifier, mode=settings.owners, owners_of=projects.item_owners
        ),
        facts=service.Config(mode=settings.facts, tz=tz, is_outside=trust.is_outside),
        collect=collect,
        google=google,
        accounts=accounts,
        sorting=sorter.Sorting(
            db,
            sorter_ports.Ports(
                domains=domains,
                projects=projects.SorterProjects(db),
                sources=Sources(accounts, collect),
                queue=sort_queue,
            ),
            sender,
            sorter.Config(
                mode=settings.sorter,
                accounts=tuple(settings.sorter_accounts),
                tz=tz,
                binary=settings.sorter_claude,
            ),
        ),
        notifier=notifier,
    )


def _drive_own(named: list[str]) -> tuple[str, ...]:
    """The hub's own Google accounts: what they change in Drive is no news. From the settings, else the service account key."""
    if named:
        return tuple(a.lower() for a in named)
    try:
        path = Path(BrainSettings().google_sa_key_file).expanduser()
        return (str(json.loads(path.read_text())["client_email"]).lower(),)
    except (OSError, ValueError, KeyError, TypeError):
        return ()  # no key here (or none that says who): then every edit is news
