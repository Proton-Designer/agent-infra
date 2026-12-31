"""AI news: once an hour the feeds are read, once a morning Haiku chooses a few, Home shows them. No phone alert, no message.

One pass is `turn`. A feed that fails is skipped until the next hour. No Claude account, or no answer: the choice waits half an
hour, and yesterday's stays. Switched off (hub_state `news_mode`), nothing is read."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
from hub.news.choose import Candidate, Chooser
from hub.news.feeds import FRESH, SOURCES, Item, Source
from hub.rooms.errors import HubError
from hub.sorter.service import ACCOUNT_KEY, pressure_high
from hub.sorter.session import SorterDown

log = logging.getLogger("hub.news")

MODE_KEY, FETCHED_KEY, DAY_KEY, RETRY_KEY = "news_mode", "news_fetched", "news_day", "news_retry"
EVERY, RETRY = timedelta(hours=1), timedelta(minutes=30)
HOUR = 6  # the choice is made at the first turn after this hour, in the hub's zone
TICK_S, AT_ONCE, TIMEOUT_S = 60, 4, 20.0
KEEP, LOOK_BACK = timedelta(days=30), timedelta(hours=40)
PER_KIND = {"lab": 40, "press": 30, "talk": 25, "quiet": 45}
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
                        "INSERT INTO news_items(id, source, kind, title, link, points, at, seen_at, old) VALUES (?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(id) DO UPDATE SET points=MAX(points, excluded.points), seen_at=excluded.seen_at",
                        # without dates, everything on the first look was there before
                        (i.id, i.source, i.kind, i.title, i.link, i.points, iso(i.at or now), iso(now), int(i.at is None and not known)),
                    )  # fmt: skip
            # what a page without dates still lists was seen just now, so it stays known
            await c.execute("DELETE FROM news_items WHERE seen_at < ? AND old=0", (iso(now - KEEP),))  # fmt: skip
        return len(got)

    async def candidates(self, now: datetime) -> list[Candidate]:
        out: list[Candidate] = []
        for kind, limit in PER_KIND.items():
            rows = await self.db.fetchall(
                "SELECT id, source, kind, title, points FROM news_items i WHERE kind=? AND old=0 AND at >= ?"
                " AND NOT EXISTS (SELECT 1 FROM news_picks p WHERE p.item_id=i.id) ORDER BY at DESC, id LIMIT ?",
                (kind, iso(now - LOOK_BACK), limit),
            )
            out += [Candidate(**dict(r)) for r in rows]
        return out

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
        account = await self._account()
        if account is None or await self.busy():
            return False
        items = await self.candidates(now)
        picks: list[choose.Pick] = []
        if items:
            try:
                raw = await self.make(account).choose(items, await self._marked("more"), await self._marked("less"))  # fmt: skip
            except SorterDown as e:
                log.warning("news: no answer (%s)", e.kind)
                return False
            picks = choose.check(raw, items)
        async with self.db.write() as c:
            for n, p in enumerate(picks):
                await c.execute(
                    "INSERT OR IGNORE INTO news_picks(item_id, day, section, position, line, why) VALUES (?,?,?,?,?,?)",
                    (p.id, day, p.section, n, p.line, p.why),
                )
        await self._keep(DAY_KEY, day, now)
        log.info("news: %d of %d chosen", len(picks), len(items))
        return True

    # ---- for the page ----------------------------------------------------------------------------
    async def days(self, limit: int = 7) -> list[str]:
        rows = await self.db.fetchall("SELECT DISTINCT day FROM news_picks ORDER BY day DESC LIMIT ?", (limit,))  # fmt: skip
        return [r["day"] for r in rows]

    async def shown(self, day: str) -> list[Shown]:
        rows = await self.db.fetchall(
            "SELECT p.item_id AS id, p.section, p.line, p.why, i.title, i.source, i.link, i.at, p.mark FROM news_picks p"
            " JOIN news_items i ON i.id=p.item_id WHERE p.day=?"
            " ORDER BY CASE p.section WHEN 'new' THEN 0 WHEN 'talk' THEN 1 ELSE 2 END, p.position",
            (day,),
        )
        return [Shown(**dict(r)) for r in rows]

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
