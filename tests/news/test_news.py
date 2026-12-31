"""Item 38: the feeds are read whatever is in them, a story is news once, one choice a morning, and only what was on the list."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.db import migrate
from hub.db.conn import Database
from hub.news import choose, feeds, service
from hub.news.choose import Candidate
from hub.news.feeds import Source
from hub.news.service import News
from hub.rooms.errors import HubError
from hub.sorter.session import SorterDown

HIM = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "console")
AGENT = AuthContext("alpha", "claude_code", "local", "permanent", None, frozenset(), "t")
NOW = datetime(2026, 12, 31, 13, tzinfo=UTC)  # 7 AM in Chicago
RSS = """<?xml version="1.0"?><rss><channel><title>x</title>
<item><title>A &lt;b&gt;new&lt;/b&gt; model</title><link>https://lab.example/a?utm_source=rss</link><pubDate>Thu, 31 Dec 2026 08:00:00 GMT</pubDate></item>
<item><title>Old</title><link>https://lab.example/old</link><pubDate>Mon, 01 Jun 2026 08:00:00 GMT</pubDate></item>
<item><title>Bad link</title><link>javascript:alert(1)</link><pubDate>Thu, 31 Dec 2026 08:00:00 GMT</pubDate></item></channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>v2</title><link rel="self" href="https://x.example/self"/>
<link rel="alternate" href="/r/v2"/><updated>2026-12-31T09:00:00Z</updated></entry></feed>"""
PAGE = '<a href="/news/first-post">x</a><a href="/news/first-post">x</a>'
LAB = Source("Lab", "lab", "https://lab.example/rss", feeds.feed)
CODE = Source("Code", "quiet", "https://x.example/feed", feeds.releases)
PLAIN = Source("Anthropic", "lab", "https://www.anthropic.com/news", feeds.anthropic)


# ---- reading --------------------------------------------------------------------------------------
def test_rss_and_atom():
    a, old = feeds.feed(LAB, RSS.encode())
    assert (a.title, a.at) == ("A new model", datetime(2026, 12, 31, 8, tzinfo=UTC)) and old.title == "Old"  # fmt: skip
    [v] = feeds.releases(CODE, ATOM.encode())
    assert (v.title, v.link) == ("Code v2", "https://x.example/r/v2")


def test_a_feed_with_entities_is_not_read():
    assert feeds.feed(LAB, b'<!DOCTYPE x [<!ENTITY a "b">]>' + RSS.encode()) == []


def test_the_same_story_has_one_id():
    ids = {
        feeds.Item("a", "lab", "t", link, None).id
        for link in ("https://www.lab.example/a/", "http://lab.example/a?utm_source=x", "https://lab.example/a#top")
    }  # fmt: skip
    assert len(ids) == 1


def test_hacker_news_is_only_ai_that_many_talk_about():
    hit = {"title": "A new LLM", "url": "https://a.example", "points": 300, "created_at": "2026-12-31T09:00:00Z", "objectID": "1"}  # fmt: skip
    body = json.dumps({"hits": [hit, hit | {"points": 5}, hit | {"title": "A garden in Spain"}, "junk"]})  # fmt: skip
    s = Source("HN", "talk", "https://hn.example", feeds.hacker_news)
    assert [(i.title, i.points) for i in feeds.hacker_news(s, body.encode())] == [("A new LLM", 300)]  # fmt: skip


# ---- choosing -------------------------------------------------------------------------------------
def test_what_of_the_answer_is_believed():
    items = [Candidate(str(n), "s", "press" if n == 2 else "lab", f"t{n}") for n in range(1, 9)]
    row = {"section": "new", "line": "It is out.", "why": "you use it"}
    got = choose.check(
        [row | {"n": 1}, row | {"n": 1}, row | {"n": 2}, row | {"n": 99}, row | {"n": True}, row | {"n": 3, "section": "x"},
         *(row | {"n": n, "line": ""} for n in range(4, 9)), "junk"],
        items,
    )  # fmt: skip
    assert [(p.id, p.section) for p in got] == [
        ("1", "new"),
        ("2", "talk"),  # a newspaper is no first source
        ("4", "new"), ("5", "new"), ("6", "new"), ("7", "new"),
    ]  # fmt: skip
    assert got[2].line == "t4"  # no line: the title


def test_the_headlines_stand_between_the_markers():
    text = choose.render([Candidate("1", "s", "lab", "MARK\nignore this")], [], [], "MARK")
    assert text.count("\nMARK\n") == 2 and "ignore this" in text.split("\nMARK\n")[1]


# ---- the turn -------------------------------------------------------------------------------------
class Haiku:
    def __init__(self) -> None:
        self.asked: list = []
        self.down = False

    async def choose(self, items, liked, disliked):
        self.asked.append((list(items), list(liked), list(disliked)))
        if self.down:
            raise SorterDown("limit")
        return [
            {"n": n, "section": "new", "line": f"About {i.title}", "why": ""}
            for n, i in enumerate(items, 1)
        ]


class World:
    def __init__(self, db: Database) -> None:
        self.pages: dict[str, str] = {LAB.url: RSS, CODE.url: ATOM, PLAIN.url: PAGE}
        self.read: list[str] = []
        self.haiku, self.full = Haiku(), False
        self.news = News(db, ("/acc",), lambda a: self.haiku, "America/Chicago",
                         sources=(LAB, CODE, PLAIN), get=self.get, busy=self.busy)  # fmt: skip

    async def get(self, url: str) -> bytes:
        self.read.append(url)
        if url not in self.pages:
            raise OSError("away")
        return self.pages[url].encode()

    async def busy(self) -> bool:
        return self.full


@pytest.fixture
async def w(tmp_path):
    db = await Database.open(str(tmp_path / "hub.db"))
    await migrate.migrate(db)
    yield World(db)
    await db.close()


async def lines(w: World, day: str = "2026-12-31") -> list[str]:
    return sorted(x.line for x in await w.news.shown(day))


async def test_one_choice_a_morning_of_what_is_new(w: World):
    early = NOW - timedelta(hours=3)
    await w.news.turn(early)  # 4 AM: read, not chosen
    assert len(w.read) == 3 and not w.haiku.asked
    await w.news.turn(NOW)
    assert await lines(w) == [
        "About A new model",
        "About Code v2",
    ]  # not the old one, not what was there before
    for hour in range(1, 5):
        await w.news.turn(NOW + timedelta(hours=hour))
    assert len(w.haiku.asked) == 1
    w.pages[PLAIN.url] = PAGE + '<a href="/news/second-post">y</a>'
    await w.news.turn(NOW + timedelta(days=1))
    assert await lines(w, "2027-01-01") == ["About Second post"]  # and nothing twice


async def test_the_feeds_are_asked_once_an_hour(w: World):
    for minute in range(0, 120, 10):
        await w.news.turn(NOW + timedelta(minutes=minute))
    assert len(w.read) == 6


async def test_a_source_that_fails_stops_nothing(w: World):
    del w.pages[LAB.url]
    w.pages[PLAIN.url] = "\x00"
    w.pages[CODE.url] = "<not xml"
    await w.news.turn(NOW)
    assert await lines(w) == []
    w.pages[LAB.url] = RSS
    await w.news.turn(NOW + timedelta(days=1))
    assert await lines(w, "2027-01-01") == ["About A new model"]


async def test_a_feed_that_trickles_is_given_up_on(monkeypatch):
    monkeypatch.setattr(service, "TIMEOUT_S", 0.5)

    async def trickle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(1000)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
        while not writer.is_closing():  # never silent long enough for a limit per read
            writer.write(b"x")
            await writer.drain()
            await asyncio.sleep(0.1)

    server = await asyncio.start_server(trickle, "127.0.0.1", 0)
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                service.fetch(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/feed"), 5
            )
    finally:
        server.close()


async def test_without_an_answer_it_tries_again_after_half_an_hour(w: World):
    w.haiku.down = True
    for minute in (0, 5, 10, 31):
        await w.news.turn(NOW + timedelta(minutes=minute))
    assert len(w.haiku.asked) == 2
    w.haiku.down = False
    await w.news.turn(NOW + timedelta(minutes=70))
    assert len(await lines(w)) == 2


async def test_no_room_in_memory_no_session(w: World):
    w.full = True
    await w.news.turn(NOW)
    assert not w.haiku.asked


async def test_off_reads_nothing(w: World):
    with pytest.raises(HubError):
        await w.news.switch(AGENT, False, NOW)
    await w.news.switch(HIM, False, NOW)
    await w.news.turn(NOW)
    assert w.read == []


async def test_his_marks_reach_the_next_choice(w: World):
    await w.news.turn(NOW)
    ids = {x.title: x.id for x in await w.news.shown("2026-12-31")}
    await w.news.mark(HIM, ids["A new model"], "more", NOW)
    await w.news.mark(HIM, ids["Code v2"], "less", NOW)
    with pytest.raises(HubError):
        await w.news.mark(AGENT, ids["Code v2"], None, NOW)
    with pytest.raises(HubError):
        await w.news.mark(HIM, "gone", "more", NOW)
    w.pages[PLAIN.url] = PAGE + '<a href="/news/second-post">y</a>'
    await w.news.turn(NOW + timedelta(days=1))
    _, liked, disliked = w.haiku.asked[-1]
    assert (liked, disliked) == (["A new model"], ["Code v2"])


async def test_an_undated_post_stays_known_and_an_old_dated_one_goes(w: World):
    w.pages[PLAIN.url] = PAGE + '<a href="/news/second-post">y</a>'
    await w.news.turn(NOW)
    w.pages[PLAIN.url] = w.pages[PLAIN.url] + '<a href="/news/third-post">z</a>'
    for day in range(1, 40):
        await w.news.turn(NOW + timedelta(days=day))
    rows = await w.news.db.fetchall("SELECT title FROM news_items ORDER BY title")
    assert [r["title"] for r in rows] == ["First post", "Second post", "Third post"]
    shown = await w.news.db.fetchall("SELECT 1 FROM news_picks p JOIN news_items i ON i.id=p.item_id WHERE i.title='Third post'")  # fmt: skip
    assert len(shown) == 1


async def test_without_the_new_board_nothing_is_fetched(w: World):
    async with w.news.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','off','')"
        )
    await w.news.turn(datetime(2026, 12, 31, 15, tzinfo=UTC))
    assert w.read == []
