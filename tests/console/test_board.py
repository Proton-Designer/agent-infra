"""The Board page: his own session only, each press once from the button to the database, words from outside escaped, and the
two-step questions cannot be skipped."""

from __future__ import annotations

import html as html_lib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from hub.agents import service
from hub.auth.deps import AuthContext
from hub.console import board_router, confirm
from hub.facts import service as facts
from hub.facts.rules import Category
from hub.items import store
from hub.messages import attention
from hub.owners.service import Route
from hub.trust import service as trust
from tests.console.test_console import HX, client, login

EVIL = "<img src=x onerror=alert(1)>"
DO = "/dashboard/board-do/"
HIM = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t")
ALPHA = AuthContext("alpha", "sdk_worker", "local", "permanent", None, frozenset({"hub:send"}), "t")
POSTS: dict[str, dict[str, Any]] = {
    "mode": {"part": "facts", "to": "shadow"},
    "alerts": {"to": "stop"},
    "tap": {"tap_id": "x", "answer": "yes"},
    "answer": {"question_id": "x", "answer": "yes"},
    "undo": {"change_id": "x"},
    "find": {"q": "x"},
    "forget": {"phrase": "x y z"},
    "item": {"item_id": "x", "press": "done"},
    "list": {"name": "critical", "entries": "a@example.test"},
    "speakers": {"ids": ["alpha"]},
    "routes": {"area": "*", "lines": "alpha: mail"},
    "subject": {"name": "Blue Kite", "kind": "venture"},
    "fact": {"subject": "Blue Kite", "attribute": "status", "to": "remove"},
}


def now() -> datetime:
    return datetime.now(UTC)


async def state(hub, key: str) -> str | None:
    r = await hub.db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
    return r["value"] if r else None


async def put(hub, key: str, value: str) -> None:
    async with hub.db.write() as c:
        await facts.put_state(c, key, value, now())


async def press(c: httpx.AsyncClient, what: str, **data: Any) -> str:
    r = await c.post(DO + what, data=data, headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="board-root"' in r.text and "style=" not in r.text and "<script" not in r.text
    return r.text


def said(page: str) -> tuple[str, str]:
    """Where the page says what came of it, and what."""
    m = re.search(r'data-qa="board-said" data-at="([^"]+)">(.*?)</p>', page, re.S)
    assert m, "the page says nothing"
    return m[1], html_lib.unescape(m[2])


def token(page: str) -> str:
    m = re.search(r'name="ct" value="([^"]+)"', page)
    assert m, "no question was asked"
    return m[1]


async def item(hub, title: str = "Harbor Cafe call", hours: float | None = 5, n: str = "g1") -> str:
    at = now() + timedelta(hours=hours) if hours is not None else None
    seen = store.Seen(
        kind="calendar" if at else "mail", aliases=(("gmail", n),), seen_at=now(), title=title, start_at=at,
        end_at=at + timedelta(minutes=30) if at else None, outside=True,
    )  # fmt: skip
    async with hub.db.write() as c:
        got = await store.upsert(c, seen, now())
    assert got.item_id
    return got.item_id


async def tap(hub, subject: str = "invoice 7, 40 dollars", act: str = trust.MONEY) -> str:
    async with hub.db.write() as c:
        return await trust.open_tap(c, act, subject, "alpha", now())


async def question(hub, quote: str = "", value: str = "Harbor Street 1") -> str:
    """An agent that may not speak for him says he said something."""
    await facts.add_subject(hub.db, HIM, "Harbor Cafe", "venture", [], now())
    out = await facts.remember(
        hub.db, ALPHA,
        facts.Remember("Harbor Cafe", "address", value, quote=quote or f"Harbor Cafe is at {value}", origin="his_words"),
        now(), hub.app.state.board.facts,
    )  # fmt: skip
    assert out.question_id, out
    return out.question_id


@pytest.fixture
async def c(hub) -> httpx.AsyncClient:
    await hub.make("alpha")
    return await login(hub)


# ---- who
async def test_only_his_own_session_gets_in_and_a_press_needs_the_header(hub):
    agent = await hub.make("alpha")
    boss = await service.create_permanent(  # an agent with the owner tier: the other console pages let it in
        hub.db, None, id="boss", kind="claude_code", tier="owner", scopes=["admin", "hub:read"], allow_owner=True,
    )  # fmt: skip
    anon, mine = client(hub.app), await login(hub)
    before = await hub.db.fetchall("SELECT key, value FROM hub_state ORDER BY key")
    assert (await anon.get("/dashboard/board")).status_code == 303
    for token_ in (agent, boss.token):
        a = client(hub.app, cookies={"hub_session": token_})
        assert (await a.get("/dashboard/board")).status_code == 403
        for path, data in POSTS.items():
            assert (await a.post(DO + path, data=data, headers=HX)).status_code == 403, path
    paths = {r.path.removeprefix(DO) for r in board_router.router.routes if r.path.startswith(DO)}  # type: ignore[attr-defined]  # fmt: skip
    assert paths == set(POSTS)  # a new press has to be added here
    for path, data in POSTS.items():
        assert (await anon.post(DO + path, data=data, headers=HX)).status_code == 401, path
        assert (await mine.post(DO + path, data=data)).status_code == 403, path
        far = {**HX, "Origin": "https://elsewhere.test"}
        assert (await mine.post(DO + path, data=data, headers=far)).status_code == 403, path
    assert await hub.db.fetchall("SELECT key, value FROM hub_state ORDER BY key") == before


async def test_the_public_host_serves_it_only_behind_the_pin(tmp_path):
    from hub.app import create_app
    from hub.config import Settings

    origin = "https://hub.example.test"
    st = Settings(db_path=str(tmp_path / "p.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True, public_port=0, public_base_url=origin)  # fmt: skip
    app = create_app(st)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app.state.public_app)
        async with httpx.AsyncClient(transport=transport, base_url=origin) as pub:
            assert (await pub.get("/dashboard/board")).headers["location"] == "/os/login"
            for path, data in POSTS.items():
                r = await pub.post(DO + path, data=data, headers=HX)
                assert r.status_code == 303 and r.headers["location"] == "/os/login", path


async def test_with_every_part_off_the_page_loads_and_each_section_says_so(hub, c):
    r = await c.get("/dashboard/board")
    assert r.status_code == 200 and "default-src 'self'" in r.headers["content-security-policy"]
    for line in (
        "Every part is off", "Nothing needs you", "Nothing saved yet", "Nothing on the board",
        "No card has been built yet", "“Remember what you say” is off, so no agent gets this",
    ):  # fmt: skip
        assert line in r.text, line
    body = r.text.split('id="board-root"')[1].split("</main>")[0]
    assert "style=" not in body and "<script" not in body  # CSP: neither would run
    assert body.count('data-qa="board-part"') == 6


# ---- the parts
async def test_off_and_shadow_are_one_press_and_on_is_two(hub, c):
    assert said(await press(c, "mode", part="facts", to="shadow")) == (
        "status",
        "Remember what you say: trial.",
    )
    assert await state(hub, "facts_mode") == "shadow"
    for extra in ({}, {"ct": "yes"}, {"ct": confirm.mint("board-on", "owners", "ayman")}):
        asked = await press(c, "mode", part="facts", to="on", confirm="yes", **extra)
        assert (
            "Switch on: Remember what you say?" in asked
            and "every agent is told what is true" in asked
        )
        assert await state(hub, "facts_mode") == "shadow"
    ct = token(asked)
    assert (
        said(await press(c, "mode", part="facts", to="on", ct=ct))[1]
        == "Remember what you say: on."
    )
    assert await state(hub, "facts_mode") == "on"
    await press(c, "mode", part="facts", to="off")
    assert (
        "already done" in said(await press(c, "mode", part="facts", to="on", ct=ct))[1]
    )  # a token works once
    assert await state(hub, "facts_mode") == "off"
    bad = await c.post(DO + "mode", data={"part": "attention", "to": "on"}, headers=HX)
    assert bad.status_code == 400


@pytest.mark.parametrize("part", ["trust", "facts", "calendar", "gmail", "sender", "owners"])
async def test_every_part_really_changes(hub, c, part, monkeypatch):
    monkeypatch.setattr(attention, "ON", True)
    b = hub.app.state.board
    await put(hub, "items_sender_mode", "on" if part == "owners" else "off")
    await press(c, "mode", part=part, to="on", ct=token(await press(c, "mode", part=part, to="on")))
    from hub.collectors import config

    got = {
        "trust": await trust.mode(hub.db),
        "facts": await facts.mode(hub.db, b.facts),
        "calendar": await config.mode(hub.db, config.CALENDAR_MODE_KEY, "off"),
        "gmail": await config.mode(hub.db, config.GMAIL_MODE_KEY, "off"),
        "sender": await b.sender.mode(),
        "owners": await b.owners.mode(),
    }
    assert got[part] == "on"


async def test_the_status_says_why_it_is_quiet(hub, c):
    await put(hub, "items_sender_mode", "on")
    await put(hub, "owners_mode", "on")
    await put(hub, "collect_gmail_mode", "on")
    async with hub.db.write() as db:
        await store.collector_on(db, "mail", now())
        await db.execute("UPDATE collectors SET alarm=1, alarm_at='2027-01-01T00:00:00.000Z'")
    page = html_lib.unescape((await c.get("/dashboard/board")).text)
    for why in (
        "HUB_ATTENTION is off", "Nowhere to push to", "until alerts are on", "No agent is on a list yet",
        "may need a new sign-in", "Last read never",
    ):  # fmt: skip
        assert why in page, why


async def test_stop_and_resume_alerts(hub, c):
    page = await press(c, "alerts", to="stop")
    assert said(page)[1].startswith("Stopped.") and "Resume alerts" in page
    assert await state(hub, "items_sender_stopped")
    page = await press(c, "alerts", to="resume")
    assert said(page)[1] == "Alerts are on again." and "Stop alerts" in page
    assert not await state(hub, "items_sender_stopped")


async def test_the_switches_are_read_by_the_parts(hub, c):
    from hub.collectors import config

    b = hub.app.state.board
    assert not await b.sender.titles() and not await config.open_mail(hub.db, b.collect)
    for part in ("titles", "open_mail"):
        await press(c, "mode", part=part, to="on")
        assert not await b.sender.titles() or part == "open_mail"
        await press(c, "mode", part=part, to="on", ct=token(await press(c, "mode", part=part, to="on")))  # fmt: skip
    assert await b.sender.titles() and await config.open_mail(hub.db, b.collect)
    assert said(await press(c, "mode", part="titles", to="off")) == ("switches", "Details in phone alerts: off.")  # fmt: skip
    assert not await b.sender.titles()


@pytest.mark.parametrize("to", ["on", "off"])
async def test_a_push_holds_the_title_only_with_the_switch(hub, c, to):
    from hub.items.plan import Notice

    await put(hub, "items_sender_mode", "shadow")
    await put(hub, "items_push_titles", to)
    i, at = await item(hub), now()
    async with hub.db.write() as db:
        n = Notice(
            "change", "", "Moved: Harbor Cafe call", "now", False, at, at + timedelta(hours=1)
        )
        await hub.app.state.board.sender.put(db, i, n, at)
    row = await hub.db.fetchone(
        "SELECT text FROM item_outbox WHERE item_id=? AND purpose='change'", (i,)
    )
    assert ("Harbor Cafe" in row["text"]) is (to == "on")


# ---- taps
async def test_a_tap_is_answered_once_here(hub, c):
    first, second = await tap(hub), await tap(hub, "invoice 8")
    page = (await c.get("/dashboard/board")).text
    assert "invoice 7, 40 dollars" in page and "Asked by alpha" in page and "Money" in page
    page = await press(c, "tap", tap_id=first, answer="yes")
    assert said(page) == ("taps", "You said yes. It counts once, for exactly this.")
    assert "invoice 7" not in page and "invoice 8" in page
    assert "already answered" in said(await press(c, "tap", tap_id=first, answer="no"))[1]
    await press(c, "tap", tap_id=second, answer="no")
    rows = await hub.db.fetchall("SELECT id, answer FROM owner_taps")
    assert {r["id"]: r["answer"] for r in rows} == {first: "yes", second: "no"}
    assert "no longer there" in said(await press(c, "tap", tap_id="gone", answer="yes"))[1]


async def test_a_tap_that_ran_out_says_so(hub, c):
    t = await tap(hub)
    async with hub.db.write() as db:
        await db.execute("UPDATE owner_taps SET expires_at='2026-01-01T00:00:00.000Z'")
    assert "expired" in said(await press(c, "tap", tap_id=t, answer="yes"))[1]


# ---- facts
async def test_a_question_is_answered_undone_and_a_stale_form_says_so(hub, c):
    await put(hub, "facts_mode", "on")
    q = await question(hub)
    page = html_lib.unescape((await c.get("/dashboard/board")).text)
    assert "alpha says you said that Harbor Cafe's address is Harbor Street 1. Did you?" in page
    page = await press(c, "answer", question_id=q, answer="yes")
    assert (
        said(page)[1] == "Saved."
        and "Nothing needs you" in page
        and 'data-qa="board-question"' not in page
    )
    assert "already closed" in said(await press(c, "answer", question_id=q, answer="yes"))[1]
    change = await hub.db.fetchone("SELECT id FROM fact_changes WHERE attribute='address'")
    page = await press(c, "undo", change_id=change["id"])
    assert said(page) == ("changes", "Undone.")
    assert not await hub.db.fetchone("SELECT 1 FROM facts WHERE state='current'")
    assert "already undone" in said(await press(c, "undo", change_id=change["id"]))[1]


async def test_no_question_about_a_fact_that_has_ended_before_the_sweep_has_filed_it(hub, c):
    await put(hub, "facts_mode", "on")
    on = facts.Config(mode="on")
    await facts.add_subject(hub.db, HIM, "Blue Kite", "venture", [], now())
    said_ = facts.Remember("Blue Kite", "status", "paused", valid_to=now() + timedelta(days=1))
    fid = (await facts.remember(hub.db, HIM, said_, now(), on)).fact_id
    async with hub.db.write() as x:
        await x.execute(
            "INSERT INTO fact_questions(id, topic, why, subject_id, fact_id, created_at)"
            " SELECT 'q1', 'check:x', 'check', subject_id, id, ? FROM facts WHERE id=?",
            (facts.iso(now()), fid),
        )
    asks = "Is Blue Kite still paused?"
    assert asks in (await c.get("/dashboard/board")).text
    async with hub.db.write() as x:
        await x.execute("UPDATE facts SET valid_to=? WHERE id=?", (facts.iso(now()), fid))
    assert asks not in (await c.get("/dashboard/board")).text


async def test_a_wrong_answer_keeps_what_he_typed_and_facts_off_saves_nothing(hub, c):
    await put(hub, "facts_mode", "on")
    q = await question(hub)
    page = await press(c, "answer", question_id=q, typed='next "week"')
    assert "answer with yes, no" in said(page)[1] and "next &#34;week&#34;" in page
    assert "write an answer first" in said(await press(c, "answer", question_id=q))[1]
    await put(hub, "facts_mode", "off")
    assert "facts are not on" in said(await press(c, "answer", question_id=q, answer="yes"))[1]
    assert not await hub.db.fetchone("SELECT 1 FROM facts")


async def test_lookup_and_forget_name_what_goes_first(hub, c):
    await put(hub, "facts_mode", "on")
    await press(c, "subject", name="Blue Kite", kind="venture", also="BK")
    b = hub.app.state.board
    for who, attribute, value in (
        ("Blue Kite", "status", "live"),
        ("ayman", "partner", "Blue Kite"),
        ("ayman", "tea", "green"),
    ):
        req = facts.Remember(who, attribute, value, category=Category.VENTURE if attribute == "status" else Category.OTHER)  # fmt: skip
        assert (await facts.remember(hub.db, HIM, req, now(), b.facts)).result == "saved"
    page = await press(c, "find", q="bk")
    assert "status: live" in page.split('data-qa="board-found"')[1]
    assert "LIVE: Blue Kite" in page  # the Now card
    assert "Nothing goes by that name" in await press(c, "find", q="zzz")

    asked = await press(c, "forget", phrase="Blue Kite", ct="1.2.3")
    question_ = asked.split('data-qa="board-ask"')[1].split("</ul>")[0]
    for part in ("Blue Kite (venture), also BK", "status: live", "partner: Blue Kite", "2 facts", "cannot be undone"):  # fmt: skip
        assert part in question_, part
    assert "green" not in question_
    kept = await hub.db.fetchall("SELECT value FROM facts")
    assert len(kept) == 3 and not await hub.db.fetchone("SELECT 1 FROM fact_forgotten")

    # one more fact since he was shown the list: asked again
    req = facts.Remember("Blue Kite", "color", "red")
    await facts.remember(hub.db, HIM, req, now(), b.facts)
    again = await press(c, "forget", phrase="Blue Kite", ct=token(asked))
    assert "Look again" in said(again)[1] and "color: red" in again
    page = await press(c, "forget", phrase="Blue Kite", ct=token(again))
    assert said(page)[0] == "forget" and said(page)[1].startswith("Forgotten")
    assert [r["value"] for r in await hub.db.fetchall("SELECT value FROM facts")] == ["green"]
    assert "that is you" in said(await press(c, "forget", phrase="Ayman"))[1]
    assert "write a name" in said(await press(c, "forget", phrase=" "))[1]


# ---- items
async def test_the_board_shows_the_next_days_and_the_buttons_work(hub, c):
    near, late = await item(hub), await item(hub, "Next week", 100, "g2")
    timeless = await item(hub, "A mail that matters", None, "g3")
    page = (await c.get("/dashboard/board")).text
    assert "Harbor Cafe call" in page and "A mail that matters" in page and "Next week" not in page
    assert (
        page.count("written by someone else</span>") == 2
        and f"#{near[-6:]}" in page
        and late not in page
    )
    for button, name in (("got_it", "Got it"), ("duplicate", "Duplicate"), ("wrong", "Wrong")):
        assert name in page
        at, text = said(await press(c, "item", item_id=near, press=button))
        assert at == "items" and near[-6:] in text
    acks = await hub.db.fetchall(
        "SELECT json_extract(what,'$.ack') AS a FROM item_changes WHERE a IS NOT NULL ORDER BY id"
    )
    assert [r["a"] for r in acks] == ["got_it", "duplicate", "wrong"]
    page = await press(c, "item", item_id=timeless, press="done")
    assert "is closed" in said(page)[1] and "A mail that matters" not in page
    row = await hub.db.fetchone("SELECT state, outcome FROM items WHERE id=?", (timeless,))
    assert (row["state"], row["outcome"]) == ("closed", store.OWNER_ACTED)
    assert "already closed" in said(await press(c, "item", item_id=timeless, press="got_it"))[1]
    for button in ("got_it", "done"):
        assert "no longer there" in said(await press(c, "item", item_id="gone", press=button))[1]


# ---- lists
async def test_the_mail_lists_are_saved_whole_or_not_at_all(hub, c):
    from hub.collectors import rules

    page = await press(c, "list", name="critical", entries="Pat@Example.test\n\n@bluekite.test\npat@example.test")  # fmt: skip
    assert said(page) == ("list-critical", "Saved, 2 on the list.")
    await press(c, "list", name="named", entries="kim@example.test")
    await press(c, "list", name="words", entries="Board Meeting")
    got = await rules.load_lists(hub.db)
    assert got.critical == {"pat@example.test", "bluekite.test"}
    assert got.named == {"kim@example.test"} and got.words == ("board meeting",)
    page = await press(c, "list", name="critical", entries="kim@example.test\nnot an address")
    at, text = said(page)
    assert (
        at == "list-critical" and "not an address" in text and "not an address</textarea>" in page
    )
    assert (await rules.load_lists(hub.db)).critical == got.critical
    await press(c, "list", name="words", entries="")
    assert (await rules.load_lists(hub.db)).words == ()


async def test_subjects_speakers_and_routes(hub, c):
    page = await press(c, "subject", name="Blue Kite", kind="venture", also="BK, Kite Co")
    assert said(page) == ("subjects", "Saved: Blue Kite.") and "also BK, Kite Co" in page
    await press(c, "subject", name="Harbor Cafe", kind="venture")
    at, text = said(await press(c, "subject", name="Harbor Cafe", kind="venture", also="BK"))
    assert at == "subjects" and "already belongs" in text

    assert said(await press(c, "speakers", ids=["alpha"])) == ("speakers", "Saved, 1 may pass on your words.")  # fmt: skip
    assert await trust.speakers(hub.db) == ["alpha"]
    assert "live agent" in said(await press(c, "speakers", ids=["alpha", "ghost"]))[1]
    assert await trust.speakers(hub.db) == ["alpha"]
    await press(c, "speakers")
    assert await trust.speakers(hub.db) == []

    await hub.make("bravo")
    page = await press(c, "routes", area="*", lines="bravo: mail, calendar\nalpha: mail")
    assert said(page) == ("routes", "Saved, 2 on the list.")
    assert "bravo: calendar, mail\nalpha: mail</textarea>" in page
    await press(c, "routes", area="calls", lines="alpha")
    routes = await hub.app.state.board.owners.routes(HIM)
    assert routes["*"][0] == {"agent_id": "bravo", "can": ["calendar", "mail"]}
    assert routes["calls"] == [{"agent_id": "alpha", "can": []}]
    page = await press(c, "routes", area="Two Words", lines="alpha: mail")
    assert "an area is one word" in said(page)[1] and 'value="Two Words"' in page
    assert "not registered" in said(await press(c, "routes", area="*", lines="ghost: mail"))[1]
    assert (await hub.app.state.board.owners.routes(HIM))["*"] == routes["*"]
    await press(c, "routes", area="calls", lines="")
    assert "calls" not in await hub.app.state.board.owners.routes(HIM)


# ---- words from outside
async def test_nothing_from_outside_or_an_agent_becomes_markup(hub, c):
    await put(hub, "facts_mode", "on")
    await item(hub, EVIL + " \u202eevil")
    await tap(hub, EVIL)
    await question(hub, value=EVIL)
    await facts.remember(hub.db, ALPHA, facts.Remember(EVIL, "status", "live", quote=f"{EVIL} is live", origin="his_words"), now(), hub.app.state.board.facts)  # fmt: skip
    await facts.add_subject(hub.db, HIM, "Kite " + EVIL, "venture", [EVIL + "2"], now())
    await facts.remember(hub.db, HIM, facts.Remember("Harbor Cafe", "motto", EVIL), now(), hub.app.state.board.facts)  # fmt: skip
    pages = [
        (await c.get("/dashboard/board")).text,
        await press(c, "find", q="Harbor Cafe"),
        await press(c, "find", q=EVIL),
        await press(c, "forget", phrase="Harbor Cafe"),
        await press(c, "forget", phrase=EVIL),
        await press(c, "list", name="critical", entries=EVIL),
        await press(c, "list", name="words", entries=EVIL),
        await press(c, "subject", name=EVIL * 4, kind="venture"),
        await press(c, "routes", area=EVIL, lines=EVIL),
        await press(c, "routes", area="*", lines="</textarea>" + EVIL),
    ]
    for page in pages:
        assert "<img" not in page and "</textarea><" not in page.replace("</textarea></label>", "")
        assert "\u202e" not in page and "&lt;img src=x" in page
    assert pages[0].count("&lt;img src=x") >= 5 and "[hidden U+202E]" in pages[0]


async def test_every_press_is_audited_without_a_word_of_it(hub, c):
    await put(hub, "facts_mode", "on")
    q, t, i = await question(hub, value="ZEBRAQUARTZ 1"), await tap(hub, "zebraquartz"), await item(hub, "Zebraquartz")  # fmt: skip
    presses: dict[str, dict[str, Any]] = {
        **POSTS,
        "tap": {"tap_id": t, "answer": "no"},
        "answer": {"question_id": q, "typed": "zebraquartz"},
        "find": {"q": "zebraquartz"},
        "forget": {"phrase": "zebraquartz"},
        "item": {"item_id": i, "press": "got_it"},
        "list": {"name": "words", "entries": "zebraquartz"},
        "subject": {"name": "Zebraquartz", "kind": "venture", "also": "zebraquartz two"},
        "routes": {"area": "zebraquartz", "lines": "zebraquartz: mail"},
    }
    for what, data in presses.items():
        n = (await hub.db.fetchone("SELECT COUNT(*) AS n FROM audit_log WHERE action LIKE 'board.%'"))["n"]  # fmt: skip
        await press(c, what, **data)
        rows = await hub.db.fetchall("SELECT * FROM audit_log WHERE action LIKE 'board.%'")
        assert len(rows) > n, what
    page = await press(c, "forget", phrase="zebraquartz")
    await press(c, "forget", phrase="zebraquartz", ct=token(page))
    log = json.dumps([dict(r) for r in await hub.db.fetchall("SELECT * FROM audit_log")])
    assert "zebraquartz" not in log.casefold()
    assert t in log and q in log and i in log


def test_the_routes_text_is_read_line_by_line():
    from hub.console.board_view import parse_routes

    assert parse_routes(" alpha: mail,calendar \n\nbravo") == [
        Route("alpha", frozenset({"mail", "calendar"})),
        Route("bravo", frozenset()),
    ]


async def test_an_event_somebody_else_made_is_marked_on_the_page(hub, c):
    item_id = await item(hub)
    assert "from calendar, unverified" not in (await c.get("/dashboard/board")).text
    async with hub.db.write() as w:
        await w.execute(
            "UPDATE items SET detail=json_set(detail,'$.unverified',json('true')) WHERE id=?",
            (item_id,),
        )
    assert "from calendar, unverified" in (await c.get("/dashboard/board")).text


# ---- BOARD-UI: by priority, in plain words
async def test_things_are_grouped_by_his_day_and_say_who_has_them(hub, c):
    from hub.console import board_view as view

    b = hub.app.state.board
    noon = datetime(2027, 1, 10, 18, 0, tzinfo=UTC)  # 12:00 in Chicago
    hours = {"today": 2, "tonight": 11, "tomorrow": 13, "later": 40, "none": None}
    async with hub.db.write() as db:
        for n, (name, h) in enumerate(hours.items()):
            at = noon + timedelta(hours=h) if h is not None else None
            await store.upsert(db, store.Seen(
                kind="calendar" if at else "mail", aliases=(("gmail", f"n{n}"),), seen_at=noon, title=name,
                start_at=at, end_at=at, outside=True), noon)  # fmt: skip
        await db.execute("UPDATE items SET state='owned', owner_id='alpha' WHERE title='today'")
        await db.execute(
            "UPDATE items SET state='assigned', owner_id='alpha' WHERE title='tonight'"
        )
    got = await view.page(b, noon)
    groups = {g["name"]: [i["title"] for i in g["rows"]] for g in got["items"]["groups"]}
    assert groups == {
        "Today": ["today", "tonight"], "Tomorrow": ["tomorrow"], "Later": ["later"], "No date": ["none"],
    }  # fmt: skip
    states = {i["title"]: i["state"] for g in got["items"]["groups"] for i in g["rows"]}
    assert (
        states["today"] == "Handled by alpha"
        and states["tonight"] == "alpha was asked to handle it"
    )
    assert states["tomorrow"] == "Nobody is handling it"
    assert got["summary"]["today"] == "2 things today."


async def test_the_top_line_says_how_it_stands_and_what_needs_him(hub, c):
    def line(page: str) -> str:
        return html_lib.unescape(page.split('data-qa="board-summary"')[1].split("</section>")[0])

    page = (await c.get("/dashboard/board")).text
    assert "The board is off." in line(page) and "Nothing needs you." in line(page)
    assert "Stop alerts" in line(page)
    await put(hub, "collect_gmail_mode", "shadow")
    await tap(hub)
    page = (await c.get("/dashboard/board")).text
    assert "on trial" in line(page) and "1 needs your answer." in line(page)
    assert "Mail on Home is not connected: sign in to Google" in line(page)
    # what he pressed up there is answered up there
    page = await press(c, "alerts", to="stop")
    assert 'data-qa="board-said"' in line(page) and "You stopped alerts" in line(page)
    order = [page.index(x) for x in ('data-qa="board-summary"', 'id="b-needs"', 'id="b-items"', 'id="b-facts"', 'data-qa="board-setup"', 'data-qa="board-advanced"')]  # fmt: skip
    assert order == sorted(order)


async def test_setup_lists_what_is_missing_and_closes_when_all_is_there(hub, c):
    def setup(page: str) -> str:
        return page.split('data-qa="board-setup"')[0].rsplit("<details", 1)[1]

    page = (await c.get("/dashboard/board")).text
    assert "7 to do" in page and "open" in setup(page)
    await press(c, "subject", name="Blue Kite", kind="venture")
    await press(c, "speakers", ids=["alpha"])
    await press(c, "routes", area="*", lines="alpha: mail")
    for name, entry in (("critical", "a@example.test"), ("named", "b@example.test"), ("words", "board")):  # fmt: skip
        await press(c, "list", name=name, entries=entry)
    async with hub.db.write() as db:
        for name in ("calendar", "mail"):
            await store.collector_on(db, name, now())
        await db.execute("UPDATE collectors SET last_ok=?", (facts.iso(now()),))
    page = (await c.get("/dashboard/board")).text
    assert "to do</span></h2>" not in page and "open" not in setup(page)


async def test_board_is_in_the_menu(hub, c):
    page = (await c.get("/dashboard/board")).text
    sheet = page.split('<div class="sheet"')[1]
    assert 'href="/dashboard/board"' in sheet and 'href="/dashboard/board" class="on"' in page


async def test_enter_in_the_answer_field_sends_what_was_typed(hub, c):
    """A browser presses a form's first submit button on Enter (and the phone's Go): that has to be Save, never Yes or No."""
    await put(hub, "facts_mode", "on")
    q = await question(hub)
    page = (await c.get("/dashboard/board")).text
    form = page.split(f'name="question_id" value="{q}"')[1].split("</form>")[0]
    buttons = re.findall(r"<button[^>]*>", form)
    assert len(buttons) == 3 and 'name="answer"' not in buttons[0], buttons
    assert form.index('name="typed"') < form.index("<button")


async def test_yes_comes_first_and_done_is_quiet_and_the_two_counts_are_told_apart(hub, c):
    await put(hub, "facts_mode", "on")
    await question(hub)
    await tap(hub)
    await item(hub)
    page = (await c.get("/dashboard/board")).text
    needs = page.split('data-qa="board-needs"')[1].split("</section>")[0]
    assert re.findall(r'name="answer" value="(\w+)"( class="primary")?', needs) == [
        ("yes", ' class="primary"'), ("no", "")] * 2  # fmt: skip
    assert "only for agents waiting on work" in needs
    done = re.search(r'<button[^>]*value="done"[^>]*>', page)
    assert done and "primary" not in done[0]


def test_an_answer_is_reported_in_his_words_never_in_the_rules_own():
    whys = {"saved": "nothing current", "confirmed": "same value", "history": "it has already ended",
            "scheduled": "it starts later", "claim": "this source cannot set a fact",
            "recheck": "the owning system should settle it", "asked": "it clashes with the current fact: he is asked",
            "ignored": "already recorded"}  # fmt: skip
    for result, why in whys.items():
        text = board_router.answered(facts.Outcome(result, why))
        assert why not in text and text.endswith("."), (result, text)
    assert board_router.answered(facts.Outcome("ignored", "it has ended")) == "Noted: it has ended."
