"""Item 38: the news on Home and in its drawer: Ayman's session only, headlines stay words, marks and the switch."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from hub.items.store import iso
from tests.console.test_console import HX, client
from tests.console.test_home_next import EVIL, c, plain  # noqa: F401

URL = "/dashboard/home-next/news"


async def story(hub, ident: str, section: str = "new", day: str = "2026-12-31", line: str = "A model is out") -> None:  # fmt: skip
    at = iso(datetime.now(UTC))
    async with hub.db.write() as w:
        await w.execute(
            "INSERT INTO news_items(id, source, kind, title, link, at, seen_at) VALUES (?,?,'lab',?,?,?,?)",
            (ident, "Lab", line, f"https://lab.example/{ident}", at, at),
        )
        await w.execute(
            "INSERT INTO news_picks(item_id, day, section, position, line, why) VALUES (?,?,?,0,?,'you use it')",
            (ident, day, section, line),
        )


async def press(c, path, **data):  # noqa: F811
    return await c.post(URL + path, data=data, headers=HX)


async def test_home_shows_the_newest_day_and_nothing_before_the_first(hub, c):  # noqa: F811
    assert 'data-qa="news"' not in (await c.get("/dashboard/home-next")).text
    assert "The first list comes after 6 AM." in (await c.get(URL)).text  # true before 6 too
    await story(hub, "a", day="2026-12-30", line="Yesterday’s")
    await story(hub, "b", line=EVIL)
    page = (await c.get("/dashboard/home-next")).text  # the news lines stand above what is redrawn
    assert 'data-qa="news"' in page and "Yesterday’s" not in page and EVIL not in page


async def test_the_drawer_the_days_and_the_marks(hub, c):  # noqa: F811
    await story(hub, "a", day="2026-12-30", section="quiet", line="Yesterday’s")
    await story(hub, "b")
    page = (await c.get(URL)).text
    assert "A model is out" in page and "you use it" in page and "Yesterday’s" not in page
    assert 'href="https://lab.example/b" target="_blank" rel="noopener noreferrer"' in page
    assert "Quiet signal" in plain((await c.get(URL + "?day=2026-12-30")).text)
    page = (await press(c, "/mark", id="b", to="more", day="2026-12-31")).text
    assert "✓ More like this" in page
    assert "✓" not in (await press(c, "/mark", id="b", to="clear", day="2026-12-31")).text
    assert "no longer there" in (await press(c, "/mark", id="gone", to="less")).text


async def test_each_feed_by_its_name_and_the_first_lines_are_one_of_each(hub, c):  # noqa: F811
    for n, (section, line) in enumerate((("new", "Maker one"), ("new", "Maker two"), ("talk", "The end is near"), ("quiet", "A small note"))):  # fmt: skip
        await story(hub, str(n), section=section, line=line)
    async with hub.db.write() as w:
        await w.execute("UPDATE news_picks SET claim='speculation' WHERE section='quiet'")
        await w.execute("UPDATE news_picks SET position=1 WHERE item_id='1'")
    page = plain((await c.get(URL)).text)
    assert page.index("Advancements") < page.index("Hype") < page.index("Quiet signal")
    assert page.count("Speculation") == 1
    page = (await c.get("/dashboard/home-next")).text
    lines = [plain(x) for x in page.split('class="v3-tick"')[1:]]
    assert len(lines) == 2  # the two moving lines: all three feeds are in them
    assert "Maker one" in lines[0] and "A small note" in lines[0] and "The end is near" in lines[1]
    assert lines[1].index("The end is near") < lines[1].index("Maker two")
    assert "Quiet signal · Lab · speculation" in lines[0] and "Hype · Lab" in lines[1]


async def test_a_feed_or_a_day_with_nothing_worth_it_says_so(hub, c):  # noqa: F811
    news = hub.app.state.news
    now = datetime.now(UTC)
    today = now.astimezone(ZoneInfo(news.tz)).date().isoformat()
    await story(hub, "a", day=today)
    for feed in ("new", "talk"):  # the quiet one got no answer yet: nothing is said about it
        await news._keep(f"news_day:{feed}", today, now)
    page = plain((await c.get(URL)).text)
    assert (
        page.count("Nothing worth it today.") == 1 and "Hype" in page and "Quiet signal" not in page
    )
    async with hub.db.write() as w:
        await w.execute("DELETE FROM news_picks")
    for key in ("news_day:quiet", "news_day"):
        await news._keep(key, today, now)
    assert plain((await c.get(URL)).text).count("Nothing worth it today.") == 3
    assert "Nothing worth it today" in (await c.get("/dashboard/home-next")).text


async def test_the_switch(hub, c):  # noqa: F811
    await story(hub, "b")
    assert "News is off." in (await press(c, "/switch", to="off")).text
    assert 'data-qa="news"' not in (await c.get("/dashboard/home-next/body")).text
    assert "News is on." in (await press(c, "/switch", to="on")).text


async def test_nobody_else_gets_in(hub, c):  # noqa: F811
    assert (await client(hub.app).get(URL)).status_code in (401, 403)
    assert (await client(hub.app).post(URL + "/mark", data={"id": "b", "to": "more"}, headers=HX)).status_code in (401, 403)  # fmt: skip
    assert (await c.post(URL + "/switch", data={"to": "off"})).status_code == 403  # no CSRF header
