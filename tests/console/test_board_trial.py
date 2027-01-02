"""BOARD F: the Trial tab: his own session only, nothing while the board is off, outside words escaped, each press from the
button to the database, the switch per domain asked about once when the numbers are thin."""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from hub.agents import service
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.console import board_trial_router, confirm
from hub.db.util import new_id
from hub.domains import service as domains
from hub.items.store import iso
from hub.sorter import trial
from tests.console.test_console import HX, client, login

URL = "/dashboard/board/trial"
BODY = URL + "/body"
DO = "/dashboard/board-trial/"
HIM = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "console")
EVIL = "<img src=x onerror=alert(1)>\"'‮"
POSTS: dict[str, dict[str, Any]] = {
    "mark": {"result": "x", "to": "right"},
    "auto": {"which": "x", "to": "on"},
    "forget": {"id": "x"},
    "rules": {"text": "x"},
    "purpose": {"key": "team:x", "text": "x"},
}
COUNTED = ("sort_results", "sort_examples", "domains", "hub_state", "audit_log")


def now() -> datetime:
    return datetime.now(UTC)


@pytest.fixture(autouse=True)
def fresh():
    confirm._used.clear()  # noqa: SLF001


async def run(hub, sql: str, *args: Any) -> None:
    async with hub.db.write() as c:
        await c.execute(sql, args)


async def one(hub, sql: str, *args: Any) -> Any:
    r = await hub.db.fetchone(sql, args)
    return r[0] if r else None


async def result(hub, **over: Any) -> str:
    row: dict[str, Any] = {
        "id": new_id(), "batch_id": "b", "source_id": "gmail-personal", "thread_id": new_id(),
        "outside_ids": json.dumps([new_id()]), "verdict": "task", "domain_id": None, "project_id": None,
        "new_project": "Renew the lease", "summary": "The landlord asks to renew", "why": "asks to renew", "sure": 1,
        "sender": "Dana <dana@bluekite.example>", "at": iso(now()), "sorted_at": iso(now()), "categories": "[]",
    }  # fmt: skip
    row |= over
    await run(hub, f"INSERT INTO sort_results({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values())  # noqa: S608  # fmt: skip
    return row["id"]


@pytest.fixture
async def c(hub):
    hub.app.state.settings.board = "shadow"
    await hub.make("atlas")
    mine = await login(hub)
    yield mine
    await mine.aclose()


@pytest.fixture
async def work(hub, c) -> str:
    await c.get(URL)  # the first visit writes the starting domains
    found = await one(hub, "SELECT id FROM domains WHERE name='Work'")
    await domains.set_owners(hub.db, HIM, found, [domains.Owner("agent", "atlas")], now())
    return found


async def press(c: httpx.AsyncClient, path: str, /, **data: Any) -> str:
    r = await c.post(DO + path, data=data, headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="board-root"' in r.text and "style=" not in r.text and "<script" not in r.text
    return r.text


def said(page: str) -> tuple[str, str]:
    m = re.search(r'data-qa="board-said" data-at="([^"]+)">(.*?)</p>', page, re.S)
    assert m, "the page says nothing"
    return m[1], html_lib.unescape(m[2])


def words(page: str) -> str:
    page = re.sub(r"</?bdi>", "", page)
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def row(page: str, result_id: str) -> str:
    return page.split(f'data-qa="trial-result" data-qa-id="{result_id}"')[1].split("</article>")[0]


def token(page: str) -> str:
    m = re.search(r'"ct": "([^"]+)"', page)
    assert m, "no question was asked"
    return m[1]


async def counts(hub) -> list[int]:
    return [await one(hub, f"SELECT COUNT(*) FROM {t}") for t in COUNTED]  # noqa: S608


@pytest.mark.guard
async def test_every_press_is_listed_here():
    paths = {r.path.removeprefix(DO) for r in board_trial_router.router.routes if "POST" in r.methods}  # type: ignore[attr-defined]  # fmt: skip
    assert paths == set(POSTS)


async def test_while_the_board_is_off_there_is_nothing_and_nothing_is_written(hub):
    agent = await hub.make("atlas")
    mine = await login(hub)
    result_id = await result(hub)
    before = await counts(hub)
    for who in (mine, client(hub.app), client(hub.app, cookies={"hub_session": agent})):
        for url in (URL, BODY):
            assert (await who.get(url)).status_code == 404
        for path, data in POSTS.items():
            data = data | ({"result": result_id} if path == "mark" else {})
            assert (await who.post(DO + path, data=data, headers=HX)).status_code == 404, path
    assert await counts(hub) == before
    assert await one(hub, "SELECT mark FROM sort_results") is None
    await run(hub, "INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','shadow','')")  # fmt: skip
    assert (await mine.get(URL)).status_code == 200


async def test_only_his_own_session_gets_in_and_a_press_needs_the_header(hub, c, work):
    agent = await hub.make("alpha")
    boss = await service.create_permanent(
        hub.db, None, id="boss", kind="claude_code", tier="owner", scopes=["admin", "hub:read"], allow_owner=True,
    )  # fmt: skip
    result_id = await result(hub, domain_id=work)
    presses = {
        "mark": {"result": result_id, "to": "wrong"},
        "auto": {"which": work, "to": "on"},
    }
    anon = client(hub.app)
    assert (await anon.get(URL)).status_code == 303
    assert (await anon.get(BODY)).status_code == 401
    for tok in (agent, boss.token):
        a = client(hub.app, cookies={"hub_session": tok})
        for url in (URL, BODY):
            assert (await a.get(url)).status_code == 403
        for path, data in presses.items():
            assert (await a.post(DO + path, data=data, headers=HX)).status_code == 403, path
    for path, data in presses.items():
        assert (await anon.post(DO + path, data=data, headers=HX)).status_code == 401, path
        assert (await c.post(DO + path, data=data)).status_code == 403, path
        far = {**HX, "Origin": "https://elsewhere.test"}
        assert (await c.post(DO + path, data=data, headers=far)).status_code == 403, path
    assert await one(hub, "SELECT mark FROM sort_results") is None
    assert await one(hub, "SELECT SUM(auto) FROM domains") == 0


async def test_the_empty_page(hub, c):
    r = await c.get(URL)
    assert r.status_code == 200 and "default-src 'self'" in r.headers["content-security-policy"]
    page = words(r.text)
    for want in (
        "Off: nothing new is read or sorted.",
        "Nothing to check.", "Today: no session.", "Nothing waits to be sorted.", "How often it was right",
    ):  # fmt: skip
        assert want in page, want
    assert "style=" not in r.text and "board-trial.js" in r.text
    assert '<a href="/dashboard/board/trial" class="on" aria-current="page">Trial</a>' in r.text
    for name in ("board-trial.js", "board-trial.css"):
        assert (await c.get(f"/dashboard/static/{name}")).status_code == 200
    for tab in ("owners", "settings"):
        assert 'href="/dashboard/board/trial">Trial</a>' in (await c.get(f"/dashboard/board/{tab}")).text  # fmt: skip
    for show, want in (("marked", "You haven’t checked anything yet."), ("all", "Nothing has been sorted yet.")):  # fmt: skip
        assert want in words((await c.get(BODY, params={"show": show})).text)


async def test_the_mode_line(hub, c):
    board = hub.app.state.board
    board.collect = replace(board.collect, sorter_accounts=("/claude/atlas",))
    put = "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,'') ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    await run(hub, put, "sorter_mode", "shadow")
    assert "No Claude account is chosen." in words((await c.get(URL)).text)
    await run(hub, put, "sorter_account", "/claude/atlas")
    assert "Trial: nothing is made or sent." in words((await c.get(URL)).text)
    await run(hub, put, "sorter_mode", "on")
    assert "On: what is sorted becomes projects." in words((await c.get(URL)).text)


async def test_every_outside_word_is_escaped_and_cut(hub, c, work):
    await run(
        hub,
        "INSERT INTO sources(id, kind, label, account, state, collector, created_at, updated_at)"
        " VALUES ('s1','gmail',?,'a','on','gmail:s1','','')",
        EVIL,
    )
    thread = new_id()
    await run(hub, "INSERT INTO source_chats(source_id, chat_id, name, since) VALUES ('s1',?,?,'')", thread, EVIL)  # fmt: skip
    await run(hub, "UPDATE domains SET name=? WHERE id=?", EVIL, work)
    await run(
        hub,
        "INSERT INTO board_categories(id, name, what, effect, position, created_at) VALUES ('k',?,'','now',9,'')",
        EVIL,
    )
    shown = await result(
        hub, source_id="s1", thread_id=thread, sender=EVIL, summary=EVIL, why=EVIL, new_project=EVIL, domain_id=work,
        categories='["k"]',
    )  # fmt: skip
    other = await result(hub, verdict="unclear", domain_id=work, summary=EVIL, new_project=None)
    page = (await c.get(URL)).text
    for text in (page, await press(c, "mark", result=shown, to="wrong", belongs=work)):
        assert "<img src=x" not in text and "‮" not in text
        assert "&lt;img" in text and "[hidden U+202E]" in text
    assert "Counts as" in words(row(page, shown)) and "In the trial it alerts nobody." in row(
        page, shown
    )
    assert other in page
    # a sender a megabyte long is cut on the page
    await run(hub, "UPDATE sort_results SET sender=substr(?,1,120) WHERE id=?", "x" * 1_000_000, shown)  # fmt: skip
    assert len((await c.get(URL)).text) < 100_000


async def test_marking_changing_and_taking_back(hub, c, work):
    home = await one(hub, "SELECT id FROM domains WHERE name='Personal'")
    first = await result(hub, domain_id=work)
    skip = await result(hub, verdict="skip", new_project=None)
    page = (await c.get(URL)).text
    assert "Would start a project “Renew the lease” and ask you who takes it" in words(row(page, first))  # fmt: skip
    assert f"mk-{first}-d-{home}" in page and f"mk-{first}-d-{work}" not in page
    assert "Not worth showing" in row(page, first) and "Not worth showing" not in row(page, skip)

    page = await press(c, "mark", result=first, to="right", show="open")
    # it stays in view with his mark, though "To check" no longer counts it
    assert "You marked it right." in words(row(page, first)) and f'data-focus="ch-{first}"' in page
    assert await one(hub, "SELECT mark FROM sort_results WHERE id=?", first) == "right"
    assert first not in (await c.get(URL)).text
    page = await press(c, "mark", result=first, to="wrong", belongs=home, show="marked")
    assert "You marked it wrong: it belongs to Personal." in words(row(page, first))
    assert await one(hub, "SELECT domain_id FROM sort_examples WHERE active=1") == home
    page = await press(c, "mark", result=first, to="clear", show="open")
    assert f'data-focus="mk-{first}-right"' in page and "You marked" not in row(page, first)
    assert await one(hub, "SELECT COUNT(*) FROM sort_examples WHERE active=1") == 0
    page = await press(c, "mark", result=skip, to="wrong")
    assert "You marked it wrong." in words(row(page, skip))

    page = await press(c, "mark", result="gone", to="right")
    assert said(page) == ("results", "Nothing changed: it is no longer there.")
    page = await press(c, "mark", result=first, to="wrong", belongs="gone")
    assert said(page) == ("results", "Nothing changed: that domain is no longer there.")


async def test_what_it_learned_is_listed_and_forgotten(hub, c, work):
    home = await one(hub, "SELECT id FROM domains WHERE name='Personal'")
    first = await result(hub, domain_id=work, summary=EVIL)
    await press(c, "mark", result=first, to="wrong", belongs=home)
    noise = await result(hub, domain_id=work, summary="A weekly offer")
    page = await press(c, "mark", result=noise, to="noise")
    assert EVIL not in page
    part = page.split('data-qa="trial-learned"')[1].split("</section>")[0]
    assert "Goes under Personal" in words(part) and "Not worth showing A weekly offer" in words(part)  # fmt: skip
    assert "0 of 2" in words(part)
    ident = await one(hub, "SELECT id FROM sort_examples WHERE verdict='skip'")
    page = await press(c, "forget", id=ident)
    assert said(page) == ("learned", "Forgotten.") and f'id="fg-{ident}"' not in page
    assert said(await press(c, "forget", id=ident))[1] == "Nothing changed: it is no longer there."


async def test_the_rules_are_kept_and_a_long_text_is_not_lost(hub, c, work):
    page = await press(c, "rules", text="Flights go to <b>Personal</b>.")
    assert said(page) == ("rules", "Saved.") and "Flights go to &lt;b&gt;" in page
    assert "Flights go to &lt;b&gt;" in (await c.get(URL)).text
    page = await press(c, "rules", text="y" * 1501)
    assert said(page)[1] == "Not saved: at most 1,500 characters." and "y" * 1501 in page
    assert "Flights" in await one(hub, "SELECT value FROM hub_state WHERE key='sorter_rules'")


async def test_two_presses_at_once_store_one_correction(hub, c, work):
    home = await one(hub, "SELECT id FROM domains WHERE name='Personal'")
    result_id = await result(hub, domain_id=work)
    data = {"result": result_id, "to": "wrong", "belongs": home}
    for r in await asyncio.gather(*(c.post(DO + "mark", data=data, headers=HX) for _ in range(3))):
        assert r.status_code == 200
    assert await one(hub, "SELECT COUNT(*) FROM sort_examples") == 1


async def test_the_switch_asks_once_when_the_numbers_are_thin(hub, c, work):
    async def auto() -> int:
        return await one(hub, "SELECT auto FROM domains WHERE id=?", work)

    for n in range(6):
        await trial.mark(hub.db, HIM, await result(hub, domain_id=work), n < 4, now())
    page = await press(c, "auto", which=work, to="on")
    assert "Only 6 marked, 4 right. Switch on anyway?" in words(page) and await auto() == 0
    assert 'data-focus="ask-no"' in page
    ct = token(page)
    # other numbers: it asks again
    await trial.mark(hub.db, HIM, await result(hub, domain_id=work), True, now())
    page = await press(c, "auto", which=work, to="on", ct=ct)
    assert "Only 7 marked, 5 right." in words(page) and await auto() == 0
    ct = token(page)
    page = await press(c, "auto", which=work, to="on", ct=ct)
    assert said(page) == ("accuracy", "Work: sorted tasks now go to its owner by themselves.")
    assert await auto() == 1
    assert 'aria-checked="true" aria-label="Give tasks of Work' in page
    page = await press(c, "auto", which=work, to="off")
    assert said(page)[1] == "Work: sorted tasks wait for you." and await auto() == 0
    page = await press(c, "auto", which=work, to="on", ct=ct)
    assert said(page)[1] == "That was already done." and await auto() == 0


@pytest.mark.parametrize(
    "marked,right,question",
    [
        (0, 0, "Nothing marked yet."),
        (19, 19, "Only 19 marked, 19 right."),
        (20, 17, "20 marked, only 17 right (85%)."),
        (20, 18, ""),
    ],
)
async def test_where_the_question_ends(hub, c, work, marked, right, question):
    for n in range(marked):
        await result(hub, domain_id=work, mark="right" if n < right else "wrong")
    page = await press(c, "auto", which=work, to="on")
    on = await one(hub, "SELECT auto FROM domains WHERE id=?", work)
    if question:
        assert f"{question} Switch on anyway?" in words(page) and on == 0
    else:
        assert 'data-qa="board-ask"' not in page and on == 1


async def test_a_part_has_its_own_switch_and_a_deleted_domain_has_none(hub, c, work):
    part = await one(hub, "SELECT id FROM domains WHERE name='Tenure'")
    page = (await c.get(URL)).text
    assert f'id="au-{part}"' in page and f'id="au-{work}"' in page
    assert 'id="au-unclear"' not in page and "No switch" not in page
    await domains.remove_domain(hub.db, HIM, work)
    for to in ("on", "off"):
        page = await press(c, "auto", which=work, to=to)
        assert said(page) == ("accuracy", "Nothing changed: it is no longer there.")


async def test_the_windows_the_filters_and_older(hub, c, work):
    old = iso(now() - timedelta(days=10))
    await result(hub, domain_id=work, sorted_at=old, at=old, summary="An old one")
    for n in range(trial.PAGE):
        await result(hub, domain_id=work, summary=f"Number {n:02d}")
    page = (await c.get(URL)).text
    older = re.search(r'id="older"[^>]*"before": "([^"]+)"', page)
    assert older and "An old one" not in page
    next_page = (await c.get(BODY, params={"before": html_lib.unescape(older[1])})).text
    assert "An old one" in next_page and 'id="newest"' in next_page and 'data-focus="h-results"' in next_page  # fmt: skip
    week = (await c.get(BODY, params={"days": "7"})).text
    assert re.search(r'data-th="Sorted">20<', week) and re.search(r'data-th="Sorted">21<', page)
    assert "Nothing here." in (await c.get(BODY, params={"domain": "skip"})).text
    odd = await c.get(BODY, params={"show": "x", "days": "x", "before": "x|y"})
    assert odd.status_code == 200 and "Number 00" in odd.text


async def test_the_cost(hub, c):
    await run(
        hub,
        "INSERT INTO sort_batches(id, state, started_at, lease_until, conversations, result_code, tokens_in, tokens_out,"
        " seconds) VALUES ('a','failed',?,'',1,'limit',1300,90,3.2)",
        iso(now()),
    )
    page = words((await c.get(URL)).text)
    assert "Today: 1 session for 1 conversation, 1,300 tokens in and 90 out, 3 s. 1 failed (1 the plan’s limit)." in page  # fmt: skip


async def test_the_public_host_serves_it_only_behind_the_pin(tmp_path):
    from hub.app import create_app
    from hub.config import Settings

    origin = "https://hub.example.test"
    st = Settings(db_path=str(tmp_path / "p.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True, public_port=0, public_base_url=origin)  # fmt: skip
    app = create_app(st)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app.state.public_app)
        async with httpx.AsyncClient(transport=transport, base_url=origin) as pub:
            for url in (URL, BODY):
                r = await pub.get(url)
                assert r.status_code in (303, 401, 404), url
                assert "What it sorted" not in r.text
            for path, data in POSTS.items():
                r = await pub.post(DO + path, data=data, headers=HX)
                assert r.status_code == 303 and r.headers["location"] == "/os/login", path
