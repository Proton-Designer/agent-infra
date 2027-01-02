"""AI news: once an hour the feeds are read, once a morning Haiku chooses a few for each of the three feeds (advancements, hype,
quiet signal). Home shows them and the morning message has the first of each. No phone alert, no message of its own.

One pass is `turn`. A feed that fails is skipped until the next hour. No Claude account, or no answer: the feeds not yet chosen wait
half an hour, and yesterday's stay. Switched off (hub_state `news_mode`), nothing is read."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from hub import alive
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.domains.mode import board_mode
from hub.items.store import iso, when
from hub.messages import system_posts
from hub.news import choose, feeds
from hub.news import items as news_items
from hub.news.choose import Asked, Candidate, Chooser
from hub.news.feeds import FEEDS, FRESH, HN_FEW, SETTLED, SOURCES, Item, Source
from hub.rooms.errors import HubError
from hub.sorter.service import ACCOUNT_KEY, pressure_high
from hub.sorter.session import SorterDown

log = logging.getLogger("hub.news")

MODE_KEY, FETCHED_KEY, DAY_KEY, RETRY_KEY = "news_mode", "news_fetched", "news_day", "news_retry"
EVERY, RETRY = timedelta(hours=1), timedelta(minutes=30)
HOUR = 6  # the choice is made at the first turn after this hour, in the hub's zone
TICK_S, AT_ONCE, TIMEOUT_S = 60, 4, 20.0
KEEP, LOOK_BACK, QUIET_BACK = timedelta(days=30), timedelta(hours=40), timedelta(hours=72)
# shown to a chooser: at most this many, this many of one source, and older ones only up to ENOUGH
PER_FEED, PER_SOURCE, ENOUGH = 50, 8, 30
TAKEN_DAYS = 3  # a story of these days is not told again
MARKS = 15  # liked and disliked titles that are shown to the next choice

Get = Callable[[str], Awaitable[bytes]]


@dataclass(frozen=True)
class Shown:
    id: str
    section: str
    line: str
    why: str
    title: str
    source: str
    link: str
    at: str
    mark: str | None
    claim: str | None = None
    how: str = ""


async def fetch(url: str) -> bytes:
    """A public page, with nothing that says who asks. Raises when it is not there or too large."""
    async with (
        asyncio.timeout(TIMEOUT_S),  # the whole of it: httpx's own limit starts again with every byte
        httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=True, headers={"User-Agent": "feed-reader/1.0"}) as web,
        web.stream("GET", url) as r,
    ):  # fmt: skip
        r.raise_for_status()
        out = bytearray()
        async for part in r.aiter_bytes():
            out += part
            if len(out) > feeds.MAX_BYTES:
                raise ValueError("too large")
        return bytes(out)


def how(feed: str, s: Source, points: int, age: timedelta) -> str:
    """What put a story on this feed's list, in words for the page."""
    days = max(1, round(age / timedelta(days=1)))
    after = f"after {days} day{'' if days == 1 else 's'}"
    if feed == "talk":
        return f"many discuss it: {points} points {after}" if s.kind == "talk" else "in the press"
    if feed == "quiet" and s.few:
        return f"hardly noticed: {points} point{'' if points == 1 else 's'} {after}"
    if s.official:
        return "first-hand"
    return "picked up by close readers"


class News:
    def __init__(
        self,
        db: Database,
        accounts: Sequence[str],
        make: Callable[[str], Chooser],
        tz: str,
        *,
        sources: Sequence[Source] = SOURCES,
        get: Get = fetch,
        busy: Callable[[], Awaitable[bool]] = pressure_high,
        board: Callable[[], str] = lambda: "on",
    ) -> None:
        self.db, self.accounts, self.make, self.tz = db, tuple(accounts), make, tz
        self.sources, self.get, self.busy = tuple(sources), get, busy
        self.board = board  # the setting; the console can change it while the hub runs

    # ---- settings --------------------------------------------------------------------------------
    async def _state(self, key: str) -> str:
        r = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
        return r["value"] if r else ""

    async def _keep(self, key: str, value: str, now: datetime, by: str = "news") -> None:
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE"
                " SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                (key, value, iso(now), by),
            )

    async def on(self) -> bool:
        if await board_mode(self.db, self.board()) == "off":  # it is shown on the new Home only
            return False
        return await self._state(MODE_KEY) != "off"

    async def switch(self, ctx: AuthContext, on: bool, now: datetime) -> None:
        _only_him(ctx)
        await self._keep(MODE_KEY, "on" if on else "off", now, ctx.agent_id)

    # ---- the loop --------------------------------------------------------------------------------
    async def turn(self, now: datetime) -> None:
        if not await self.on():
            return
        last = when(await self._state(FETCHED_KEY))
        if last is None or now - last >= EVERY:
            await self.collect(now)
            await self._keep(FETCHED_KEY, iso(now), now)
        local = now.astimezone(ZoneInfo(self.tz))
        day = local.date().isoformat()
        retry = when(await self._state(RETRY_KEY))
        if local.hour < HOUR or await self._state(DAY_KEY) == day or (retry and now < retry):
            return
        if not await self.choose(now, day):
            await self._keep(RETRY_KEY, iso(now + RETRY), now)

    async def collect(self, now: datetime) -> int:
        """Reads every source; what is new and fresh is stored. The number of sources that answered."""
        gate = asyncio.Semaphore(AT_ONCE)

        async def one(s: Source) -> tuple[Source, list[Item]] | None:
            async with gate:
                try:
                    body = await self.get(s.url)
                    return s, await asyncio.to_thread(s.read, s, body)
                except Exception as e:  # noqa: BLE001  one source never stops the others
                    log.info("news: %s was not read (%s)", s.name, type(e).__name__)
                    return None

        got = [x for x in await asyncio.gather(*(one(s) for s in self.sources)) if x]
        async with self.db.write() as c:
            for s, items in got:
                async with c.execute("SELECT 1 FROM news_items WHERE source=? LIMIT 1", (s.name,)) as cur:  # fmt: skip
                    known = await cur.fetchone() is not None
                for i in items:
                    if i.at and not now - FRESH <= i.at <= now + timedelta(hours=1):
                        continue
                    await c.execute(
                        "INSERT INTO news_items(id, source, kind, title, link, points, at, seen_at, old, about) VALUES (:id,:source,:kind,:title,:link,:points,:at,:seen,:old,:about)"
                        " ON CONFLICT(id) DO UPDATE SET points=MAX(points, excluded.points), seen_at=excluded.seen_at,"
                        # noticed after all: it is talked about now
                        " source=CASE WHEN source=:few AND excluded.kind='talk' THEN excluded.source ELSE source END,"
                        " kind=CASE WHEN source=:few AND excluded.kind='talk' THEN 'talk' ELSE kind END",
                        # without dates, everything on the first look was there before
                        {"id": i.id, "source": i.source, "kind": i.kind, "title": i.title, "link": i.link, "points": i.points, "at": iso(i.at or now),
                         "seen": iso(now), "old": int(i.at is None and not known), "about": i.about, "few": HN_FEW},
                    )  # fmt: skip
            # what a page without dates still lists was seen just now, so it stays known
            await c.execute("DELETE FROM news_items WHERE seen_at < ? AND old=0", (iso(now - KEEP),))  # fmt: skip
        return len(got)

    async def candidates(self, feed: str, now: datetime) -> list[Candidate]:
        """What this feed may choose from, newest first. On a slow day what came out earlier and was never shown."""
        of = {s.name: s for s in self.sources if feed in feeds.in_feed(s)}
        near = QUIET_BACK if feed == "quiet" else LOOK_BACK
        # for the quiet feed: under how many points a source's story counts as unnoticed (0: it counts none)
        few = {name: s.few if feed == "quiet" else 0 for name, s in of.items()}
        rows = await self.db.fetchall(
            "SELECT id, source, title, points, about, at FROM (SELECT i.*, ROW_NUMBER() OVER (PARTITION BY source ORDER BY"
            " at >= :near DESC, points DESC, at DESC, i.id) AS place FROM news_items i JOIN (SELECT key, value AS few FROM json_each(:few)) f ON f.key=i.source"
            " WHERE old=0 AND at >= :far AND at <= :now AND (few=0 OR (points < few AND at <= :settled))"
            " AND NOT EXISTS (SELECT 1 FROM news_picks p WHERE p.item_id=i.id))"
            " WHERE place <= :each ORDER BY at DESC, id LIMIT :most",
            {"near": iso(now - near), "far": iso(now - FRESH), "now": iso(now + timedelta(hours=1)), "settled": iso(now - SETTLED),
             "few": json.dumps(few), "each": PER_SOURCE, "most": PER_FEED},
        )  # fmt: skip
        out: list[Candidate] = []
        for r in rows:
            age, s = now - (when(r["at"]) or now), of[r["source"]]
            if age > near and len(out) >= ENOUGH:
                break
            out.append(
                Candidate(r["id"], r["source"], r["title"], r["points"], r["about"], max(0, age.days), s.official, how(feed, s, r["points"], age),
                          s.read is feeds.papers)
            )  # fmt: skip
        return out

    async def _told(self, day: str) -> list[tuple[str, str]]:
        """(day, words) of what was shown today and in the days before, in any feed."""
        since = (date.fromisoformat(day) - timedelta(days=TAKEN_DAYS)).isoformat()
        rows = await self.db.fetchall(
            "SELECT p.day, p.line, i.title FROM news_picks p JOIN news_items i ON i.id=p.item_id WHERE p.day BETWEEN ? AND ?"
            " ORDER BY p.day DESC, p.position",
            (since, day),
        )
        return [(r["day"], text) for r in rows for text in dict.fromkeys((r["line"], r["title"]))]

    async def _account(self) -> str | None:
        chosen = await self._state(ACCOUNT_KEY)
        return chosen if chosen in self.accounts else self.accounts[-1] if self.accounts else None

    async def _marked(self, mark: str) -> list[str]:
        rows = await self.db.fetchall(
            "SELECT i.title FROM news_picks p JOIN news_items i ON i.id=p.item_id WHERE p.mark=? ORDER BY p.day DESC, p.position LIMIT ?",
            (mark, MARKS),
        )
        return [r["title"] for r in rows]

    async def choose(self, now: datetime, day: str) -> bool:
        """Each feed by a chooser of its own, one after the other; one without an answer stops none. False: one has to be asked again."""
        account = await self._account()
        if account is None or await self.busy():
            return False
        for feed in FEEDS:
            if await self._state(f"{DAY_KEY}:{feed}") != day:
                await self._choose(feed, account, now, day)
        if not all(await self.chosen(day)):
            return False
        await self._keep(DAY_KEY, day, now)
        return True

    async def chosen(self, day: str) -> list[bool]:
        """For each feed: was this day's choice made (it may have found nothing worth it)?"""
        return [await self._state(f"{DAY_KEY}:{feed}") == day for feed in FEEDS]

    async def _choose(self, feed: str, account: str, now: datetime, day: str) -> None:
        told = await self._told(day)
        items = await self.candidates(feed, now)
        picks: list[choose.Pick] = []
        if items:
            asked = Asked(
                feed, items, await self._marked("more"), await self._marked("less"), [text for on, text in told if on == day],
                [text for on, text in told if on != day],
            )  # fmt: skip
            try:
                raw = await self.make(account).choose(asked)
            except SorterDown as e:
                log.warning("news: no answer for %s (%s)", feed, e.kind)
                return
            picks = choose.check(raw, asked)
        async with self.db.write() as c:
            for n, p in enumerate(picks):
                await c.execute(
                    "INSERT OR IGNORE INTO news_picks(item_id, day, section, position, line, why, claim, how) VALUES (?,?,?,?,?,?,?,?)",
                    (p.id, day, feed, n, p.line, p.why, p.claim, p.how),
                )
                async with c.execute("SELECT title, source, link, at FROM news_items WHERE id=?", (p.id,)) as cur:  # fmt: skip
                    r = await cur.fetchone()
                if r:  # an item of the source "News": it can become a task
                    await news_items.land(c, news_items.Story(p.id, p.line, **dict(r)), now)
        await self._keep(f"{DAY_KEY}:{feed}", day, now)
        log.info("news: %s: %d of %d chosen", feed, len(picks), len(items))

    # ---- for the page ----------------------------------------------------------------------------
    async def days(self, limit: int = 7) -> list[str]:
        rows = await self.db.fetchall("SELECT DISTINCT day FROM news_picks ORDER BY day DESC LIMIT ?", (limit,))  # fmt: skip
        days = [r["day"] for r in rows]
        last = await self._state(DAY_KEY)  # a day on which nothing was worth it is a day too
        return sorted({*days, last}, reverse=True)[:limit] if last and last not in days else days

    async def shown(self, day: str) -> list[Shown]:
        rows = await self.db.fetchall(
            "SELECT p.item_id AS id, p.section, p.line, p.why, i.title, i.source, i.link, i.at, p.mark, p.claim, p.how FROM news_picks p"
            " JOIN news_items i ON i.id=p.item_id WHERE p.day=?"
            " ORDER BY CASE p.section WHEN 'new' THEN 0 WHEN 'talk' THEN 1 ELSE 2 END, p.position",
            (day,),
        )
        return [Shown(**dict(r)) for r in rows]

    async def first(self, day: str) -> list[Shown]:
        """The first of each feed, then the second of each: whoever shows a few lines shows every feed."""
        rows = await self.shown(day)
        place: dict[str, int] = dict.fromkeys(FEEDS, 0)
        out: list[tuple[int, int, Shown]] = []
        for x in rows:
            out.append((place[x.section], len(out), x))
            place[x.section] += 1
        return [x for _, _, x in sorted(out, key=lambda o: o[:2])]

    async def mark(self, ctx: AuthContext, item_id: str, mark: str | None, now: datetime) -> None:
        _only_him(ctx)
        async with self.db.write() as c:
            cur = await c.execute("UPDATE news_picks SET mark=? WHERE item_id=?", (mark, item_id))
            if not cur.rowcount:
                raise HubError(404, "it is no longer there")
            await audit(c, ctx.agent_id, "news.mark", item_id, {"mark": mark or "cleared"})


def _only_him(ctx: AuthContext) -> None:
    if ctx.agent_id != system_posts.OWNER or ctx.kind != "human":
        raise HubError(403, "only Ayman can do this")


async def loop(news: News, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
    while True:
        try:
            await news.turn(clock())
            alive.beat()
        except Exception as e:  # noqa: BLE001
            log.error("news: a turn failed: %s", type(e).__name__)
        await asyncio.sleep(TICK_S)
