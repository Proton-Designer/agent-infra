# ruff: noqa: F811
"""MORNING-FIVE: Ayman's daily message is a few plain lines, only lines with something to say, and no ids."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hub.agents import wakeless
from hub.console import answerable, dod
from hub.console import service as svc
from hub.console.waiting import Waiting
from hub.db.util import new_id, now
from hub.delivery import digest, morning
from hub.public.exposure import ExposureWatch
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.digest.test_digest import dm

LATER = timedelta(minutes=1)


@pytest.fixture(autouse=True)
def quiet_machine(monkeypatch):
    async def none(db, app_state, now=None):
        return []

    async def done(db, app_state):
        return {"bad": 0, "sections": []}

    monkeypatch.setattr(svc, "service_rows", none)  # this Mac's own services are not the test's
    monkeypatch.setattr(dod, "dod_view", done)  # nor are this checkout's definition-of-done records


async def healthy(hub) -> None:
    hub.app.state.console_probe = lambda: {}
    backups = svc.backup_dir(hub.app.state.settings.db_path)
    backups.mkdir(parents=True, exist_ok=True)
    (backups / f"hub-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.db").write_bytes(b"x")


async def card(hub, who: str, title: str, state: str, team: str | None = "t1") -> str:
    task, _ = await add_message(
        hub, "ayman", room=await dm(hub, who, "ayman"), body="b", kind="task", task=True
    )
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state=?, assignee_id=?, team_id=?, title=?, updated_at=? WHERE message_id=?",
            (state, who, team, title, now(), task),
        )
        await c.execute("UPDATE members SET last_read_seq=999999 WHERE agent_id='ayman'")
    return task


async def team(hub, tid: str, name: str) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES (?,?,'mini','running',?,?)",
            (tid, name, now(), now()),
        )


async def say(hub, went_on: int = 0) -> str:
    return await morning.text(
        hub.db, hub.app.state, "ayman", went_on, datetime.now(UTC).astimezone() + LATER
    )


def test_a_title_is_said_in_words():  # every text here is made up: this repo is public
    assert morning.plain("AB-CD: paint the shed, both sides.") == "Paint the shed, both sides"
    assert morning.plain("9f9f9 Water the plants (HIGH)") == "Water the plants"
    assert (
        morning.plain("Pick a shelf: https://example.test/x - How: measure it")
        == "Pick a shelf: How: measure it"
    )
    # words that carry meaning stay
    for title in (
        "UTF-8 names on the map",
        "SHA-256 of the photos",
        "HTTP-2 for the shop",
        "GPT-5 writes the menu",
        "iOS: fix the tabs",
    ):
        assert morning.plain(title) == title
    assert morning.plain("3 May picnic, 2.5 kg of rice") == "3 May picnic, 2.5 kg of rice"


def test_what_needs_him_ends_at_a_clause_or_a_word():
    assert morning.short("Boiler is low on oil: 20 litres. Order more") == "Boiler is low on oil"
    assert (
        morning.short("One free evening: paint, glue, then rest; after that nothing")
        == "One free evening: paint, glue, then rest"
    )
    assert (
        morning.short("Sign the form, then send it back to the office today", 25) == "Sign the form"
    )
    assert (
        morning.short("Choose between the walnut and the birch shelving", 30)
        == "Choose between the walnut and…"
    )


def test_a_cut_title_never_ends_inside_a_quotation_or_bracket():
    asked = "Who should take “Garden shed rebuild (spec, drawings and the long list of boards)”?"
    assert morning.short(asked, 50) == "Who should take “Garden shed rebuild…”"
    assert (
        morning.short("Paint the fence (green, or the blue from last year) before spring comes", 30)
        == "Paint the fence…"
    )
    assert (
        morning.short(
            "Read “the long book about bees, wasps and every other thing that stings”", 30
        )
        == "Read “the long book about…”"
    )
    assert morning.short("Keep (all) of “this”") == "Keep (all) of “this”"
    assert morning.short('Screen 27" wide') == 'Screen 27" wide'
    assert (
        morning.short('Read "the long book about bees, wasps and all that stings"', 30)
        == 'Read "the long book about…"'
    )


@pytest.mark.parametrize(("green", "said"), [(True, False), (False, True), (None, True)])
async def test_public_access_is_what_the_last_check_found_not_an_old_alert(hub, green, said):
    await healthy(hub)
    hub.app.state.settings = hub.app.state.settings.model_copy(update={"public_enabled": True})

    async def check() -> bool:
        return bool(green)

    async def failed() -> bool:
        return False

    await ExposureWatch(
        hub.db, runner=failed
    ).tick()  # the failure that was reported, then the hub restarted
    watch = hub.app.state.exposure_watch = ExposureWatch(hub.db, runner=check)
    if green is not None:  # None: the first check has not run yet
        await watch.tick()
    assert ("public access is failing" in await say(hub)) is said


def test_a_chat_he_has_not_opened_for_a_day_is_one_short_clause():
    assert morning.needs(Waiting(), 0, 0) == []
    assert morning.needs(Waiting(), 0, 1) == [
        "1 chat you have not opened for over a day has a message waiting."
    ]


def test_only_a_title_he_would_understand_is_said():
    assert (
        morning.readable("Garden lights work again; Fence is painted", 60)
        == "Garden lights work again"
    )
    for title in ("Design: the new shed", "Walk: the fence", "Review of the menu", "Test the bell", "hold file for the baker",
                  "Fix garden.py", "Merge the six PRs", "agent-job holds too long", "x" * 61):  # fmt: skip
        assert morning.readable(title, 60) == "", title


def test_what_asks_something_and_what_is_only_news():
    for text in (
        "Which colour?",
        "Please look at the plan",
        "I am blocked until you sign in",
        "Approve the order",
        "",
    ):
        assert answerable.asks(text), text
    for text in (
        "The shelf is up. Nothing is needed from you.",
        "A card cannot start before another is done.",
        "Lights now switch on at dusk: https://example.test/?a=1",
    ):
        assert not answerable.asks(text), text


def test_please_asks_only_when_something_is_asked_with_it():
    for text in (
        "Please check the shelf.",
        "Paint the door, please.",
        "Your turn, please!",
        "The till is waiting for its one-time code.",
        "Paper labels only, please check.",
        "The shelf is up. Could the door wait, please?",
        "One thing left, please, the key under the mat",
        "Sign here please: https://example.test/form",
        "Please https://example.test/form",
        "I am waiting for the baker's list",
        "Waiting on a yes",
    ):
        assert answerable.asks(text), text
    for text in (
        "**Shelves now hold two rows.** Nobody has tried it. Still paper labels only, please.",
        "The wall is painted. Paper labels only, please",
        "**Checked:** the lamp. Paper only, please.**",
        "The shelf is built and waiting for its tests.",
        "It is fixed and waiting to run again.",
        "With 2,000 new cards waiting, the page is slow.",
    ):
        assert not answerable.asks(text), text


async def test_news_is_only_something_to_read_and_a_fault_is_stuck(hub):
    await healthy(hub)
    for name in ("teller", "asker", "meter"):
        await hub.make(name)
    for who, body, data in (
        ("teller", "The shelf is up.", None),
        ("asker", "Which colour for the door?", None),
        ("asker", "The paint has arrived.", None),
        (
            "meter",
            "Disk low on the shed computer: 2 GiB free. Old photos take most of it.",
            '{"kind":"disk_low"}',
        ),
    ):
        mid, _ = await add_message(hub, who, room=await dm(hub, who, "ayman"), body=body)
        async with hub.db.write() as c:
            await c.execute("UPDATE messages SET data=? WHERE id=?", (data, mid))
    lines = (await say(hub)).split("\n")
    assert lines == [
        "Needs you: 1",
        "- Which colour for the door?",
        "2 messages to read.",
        "Stuck: Disk low on the shed computer.",
        morning.OPEN_HOME,
    ], lines


async def test_a_sleeping_macbook_and_a_parked_check_are_not_stuck(hub, monkeypatch):
    await healthy(hub)

    async def checks(db, app_state):
        rows = [
            {
                "label": "Daily self-test",
                "state": "bad",
                "detail": "6/7 passed; failing: redteam-due",
            }
        ]
        return {"bad": 1, "sections": [{"title": "x", "rows": rows}]}

    async def deaf(db):
        return ["laptop-helper"]

    monkeypatch.setattr(dod, "dod_view", checks)
    monkeypatch.setattr(wakeless, "agents", deaf)
    await hub.make("laptop-helper")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine='macbook' WHERE id='laptop-helper'")
    assert "Stuck" not in await say(hub)


async def test_a_quiet_day_is_one_line(hub):
    await healthy(hub)
    text = await say(hub)
    assert text.count("\n") == 0 and text.startswith("A quiet day:") and morning.OPEN_HOME in text


async def test_a_busy_day_is_five_lines_of_names_and_titles(hub):
    await healthy(hub)
    await team(hub, "t1", "Agent Hub")
    for name in ("worker-one", "worker-two"):
        await hub.make(name)
    for i in range(5):
        await card(hub, "worker-one", f"Finished thing {i}", "completed")
    asks = await card(hub, "worker-one", "Pick the colour", "input_required")
    old = await card(hub, "worker-two", "Move the notes", "working")
    await card(hub, "worker-two", "Draw the map", "working")
    odd = await card(hub, "worker-two", "Fix garden.py", "working")
    since = (datetime.now(UTC) - timedelta(hours=30)).isoformat().replace("+00:00", "Z")
    async with hub.db.write() as c:
        for task, kind, on, at in (
            (asks, "owner", "ayman", now()),
            (old, "agent", "worker-one", since),
            (odd, "agent", "worker-one", since),
        ):
            await c.execute(
                "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_at) VALUES (?,?,?,?,'r',?)",
                (new_id(), task, kind, on, at),
            )
    text = await say(hub, went_on=2)
    assert text.split("\n") == [
        "5 finished: Agent Hub 5. Among them: “Finished thing 4” and “Finished thing 3”.",
        "Needs you: 1",
        "- Pick the colour",
        "2 questions no longer need you.",
        "Stuck: “Move the notes” has waited over a day (Agent Hub); 1 card of Agent Hub has waited over a day.",
        "Working now: Agent Hub: 1 task (Draw the map).",
        morning.OPEN_HOME,
    ]
    assert "worker-" not in text and asks not in text and "%" not in text


async def test_stuck_says_who_and_which_check_in_plain_words_and_the_two_worst_only(
    hub, monkeypatch
):
    await healthy(hub)
    await team(hub, "t1", "Agent Hub")

    async def checks(db, app_state):
        rows = [
            {
                "label": "Daily self-test",
                "state": "bad",
                "detail": "6/7 passed; failing: redteam-due, stale-code",
            },
            {"label": "Red-team: someone", "state": "stale", "detail": ""},
            {"label": "Stack RAM", "state": "stale", "detail": ""},
            {"label": "Backup restore drill", "state": "stale", "detail": ""},
            {"label": "Graph rebuild drill", "state": "stale", "detail": ""},
        ]
        return {"bad": 5, "sections": [{"title": "x", "rows": rows}]}

    async def deaf(db):
        return ["worker-one", "zz-redteam"]

    monkeypatch.setattr(dod, "dod_view", checks)
    monkeypatch.setattr(wakeless, "agents", deaf)
    await hub.make("worker-one")
    line = next(x for x in (await say(hub)).split("\n") if x.startswith("Stuck:"))
    # the failed check, then who cannot be woken; the two overdue tests are the least of it
    assert (
        line
        == "Stuck: a service is still running old code; worker one cannot be woken; and 2 more."
    ), line
    assert "definition-of-done" not in line and "redteam" not in line


async def test_the_message_sent_in_the_morning_is_the_short_one_and_the_agents_digest_is_not(hub):
    await healthy(hub)
    await hub.make("worker-one")
    await card(hub, "worker-one", "A finished thing", "completed", team=None)
    at = datetime.now(UTC) + LATER
    assert await digest.post_daily(hub.db, hub.app.state, "00:00", at)
    sent = await hub.db.fetchone(
        "SELECT body FROM messages WHERE json_extract(data,'$.alert')='daily_digest'"
    )
    assert sent is not None and len(sent["body"].split("\n")) <= 7
    assert "A finished thing" in sent["body"] and "Hub digest" not in sent["body"]
    assert (await digest.build(hub.db, at=at))["text"].startswith("Hub digest\n")


async def test_once_sent_nothing_is_built_again_that_day(hub, monkeypatch):
    await healthy(hub)
    at = datetime.now(UTC)
    assert await digest.post_daily(hub.db, hub.app.state, "00:00", at)

    async def built(*a):
        raise AssertionError("built again")

    monkeypatch.setattr(morning, "text", built)
    assert not await digest.post_daily(hub.db, hub.app.state, "00:00", at)


@pytest.mark.parametrize("status", ["paused", "stopped"])
async def test_a_team_he_paused_or_stopped_is_neither_stuck_nor_working(hub, status):
    await healthy(hub)
    await team(hub, "t1", "Resting Crew")
    await hub.make("worker-one")
    await card(hub, "worker-one", "Draw the map", "working")
    old = await card(hub, "worker-one", "Move the notes", "working")
    since = (datetime.now(UTC) - timedelta(hours=30)).isoformat().replace("+00:00", "Z")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_at) VALUES (?,?,'agent','worker-one','r',?)",
            (new_id(), old, since),
        )
    assert "Resting Crew" in await say(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status=? WHERE id='t1'", (status,))
    assert "Resting Crew" not in await say(hub)


async def test_the_news_are_one_line_the_top_story_and_the_way_to_the_feeds(hub):
    await healthy(hub)
    async with hub.db.write() as c:  # the news belong to the new board
        await c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")  # fmt: skip
    desk = hub.app.state.news
    day = datetime.now(ZoneInfo(desk.tz)).date()
    rows = [
        ("new", 0, "A lamp that reads", None), ("new", 1, "Second of its feed", None),
        ("talk", 0, "The lamp [wants](https://x.example/a) **more**", None), ("quiet", 0, "A small note", "speculation"),
    ]  # fmt: skip

    async def chosen(on: str) -> None:
        async with hub.db.write() as c:
            await c.execute("DELETE FROM news_picks")
            for n, (feed, place, line, claim) in enumerate(rows):
                await c.execute(
                    "INSERT OR IGNORE INTO news_items(id, source, kind, title, link, at, seen_at) VALUES (?,'Lamp Post','lab',?,?,?,?)",
                    (str(n), line, f"https://n.example/{n}", now(), now()),
                )
                await c.execute(
                    "INSERT INTO news_picks(item_id, day, section, position, line, claim) VALUES (?,?,?,?,?,?)",
                    (str(n), on, feed, place, line, claim),
                )

    await chosen((day - timedelta(days=1)).isoformat())
    assert "AI news" not in await say(hub)  # yesterday's are no news
    await chosen(day.isoformat())
    said = await say(hub)
    [line] = [x for x in said.splitlines() if "news" in x.lower()]
    assert line.startswith(
        "AI news: A lamp that reads (Advancements, Lamp Post). [3 feeds in News]("
    )
    assert "Second of" not in said and "A small note" not in said
    rows[:] = rows[2:]  # no advancement today: the next feed's first, its marks gone
    await chosen(day.isoformat())
    said = await say(hub)
    assert "AI news: The lamp " in said and "(Hype, Lamp Post)" in said
    assert "x.example" not in said and "**" not in said
    rows[:] = rows[1:]
    await chosen(day.isoformat())
    assert "AI news: A small note (Quiet signal, Lamp Post, speculation)" in await say(hub)
    async with hub.db.write() as c:
        await c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('news_mode','off','')")  # fmt: skip
    assert "AI news" not in await say(hub)
