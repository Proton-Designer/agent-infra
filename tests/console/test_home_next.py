"""BOARD B: the new Home: off / shadow / on, his own session only, every kind of row and what its panel says, hostile words."""

from __future__ import annotations

import html as html_lib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi.routing import APIRoute

from hub.agents import service as agents
from hub.auth.deps import AuthContext
from hub.console import stream_view, timefmt
from hub.domains import service as domains
from hub.projects import asks
from hub.teams import ask_owner
from tests.console.test_console import HX, client, login
from tests.delivery.conftest import add_message

URL = "/dashboard/home-next"
EVIL = "<img src=x onerror=alert(1)>\"'"
PRESSES: dict[str, dict[str, Any]] = {
    "style": {"to": "old"},
    "act": {"task_id": "x", "action": "done"},
    "answer": {"ask_id": "x", "choice": "0"},
    "reply": {"key": "ask:x", "text": "hi"},
    "snooze": {"key": "ops:x", "until": "1h"},
    "done": {"key": "ops:x"},
    "dismiss-all": {},
    "give": {"project": "x", "owner": "agent:atlas"},
    "owners": {"project": "x", "op": "add", "owner": "agent:atlas"},
    "domain": {"project": "x", "domain": ""},
    "bring-back": {"result": "x"},
    "done-project": {"project": "x", "to": "done"},
    "delete": {"project": "x"},
    "undo": {"change": "x"},
    "task": {"project": "x", "title": "t"},
    "message": {"project": "x", "text": "t"},
    "project/new": {"name": "Garden"},
    "chat-name": {"request_id": "x", "answer": "no"},
}
READS = ("", "/body", "/phone", "/project/new", "/project/x", "/ask/ask%3Ax")


def now() -> datetime:
    return datetime.now(UTC)


def iso(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
async def c(hub, monkeypatch):
    monkeypatch.setattr(ask_owner, "ON", True)
    hub.app.state.settings.board = "shadow"
    hub.tok = {"atlas": await hub.make("atlas"), "sage": await hub.make("sage")}
    await domains.ensure_seeded(hub.db, "shadow", now())
    mine = await login(hub)
    yield mine
    await mine.aclose()


async def project(
    hub,
    pid: str,
    name: str,
    *,
    owners: tuple[str, ...] = (),
    domain: str = "",
    done_when: str = "",
    due: str | None = None,
    summary: str = "",
    found_by: str = "ayman",
    unclear: bool = False,
    status: str = "active",
) -> str:
    """A project as the tables hold it."""
    at = iso(now())
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO goals(id, title, status, definition_of_done, due_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (pid, name, status, done_when, due, at, at),
        )
        dom = None
        if domain:
            cur = await c.execute("SELECT id FROM domains WHERE name=?", (domain,))
            dom = (await cur.fetchone())["id"]
        await c.execute(
            "INSERT INTO project_info(goal_id, domain_id, mine, unclear, summary, summary_by, found_by, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (pid, dom, int("me" in owners), int(unclear), summary, "sorter", found_by, at),
        )
        for o in owners:
            if o != "me":
                await c.execute("INSERT INTO goal_assignees(goal_id, agent_id) VALUES (?,?)", (pid, o))  # fmt: skip
    return pid


async def question(hub, asker: str = "sage", text: str = "Renew the tool?", **details: Any) -> str:
    ctx = AuthContext(asker, "sdk_worker", "local", "permanent", None, frozenset({"hub:send", "hub:read"}), "t")  # fmt: skip
    got = await ask_owner.create(hub.db, hub.app.state, ctx, text, ["Let it renew", "Cancel it"], "Let it renew", 600)  # fmt: skip
    if details:
        await asks.save(hub.db, got["ask_id"], **details)
    return got["ask_id"]


async def get(c: httpx.AsyncClient, path: str = "", **headers: str) -> str:
    r = await c.get(URL + path, headers={**HX, **headers})
    assert r.status_code == 200, r.text
    assert "style=" not in r.text
    return r.text


def body_of(page: str) -> str:
    return page[page.index('id="hx-root"') :]


def plain(page: str) -> str:
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def rows(page: str) -> list[str]:
    # NEW-HOME: what waits is in one of three places: the Decision board, Routing, and "To read" (a chat that asks nothing)
    return re.findall(
        r'data-qa="(?:ny|route|read)-row"(?: data-kind="[^"]*")? data-key="([^"]+)"', page
    )


async def panel(c, key: str) -> str:
    return await get(c, f"/ask/{quote(key, safe='')}")


def parts(page: str) -> list[str]:
    return re.findall(r'data-part="([a-z]+)"', page)


def hidden(page: str, **want: str) -> dict[str, str]:
    """The hidden fields of the first form of `page` that holds them with these values."""
    for form in re.findall(r"<form\b.*?</form>", page, re.S):
        got = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
        if all(got.get(k) == v for k, v in want.items()):
            return {k: html_lib.unescape(v) for k, v in got.items()}
    raise AssertionError(f"no such form: {want}")


# ---- off, shadow, on
async def test_off_every_route_is_404_and_home_is_as_before(hub):
    mine = await login(hub)
    try:
        hub.app.state.settings.board = "off"
        for path in READS:
            assert (await mine.get(URL + path, headers=HX)).status_code == 404, path
        for path, data in PRESSES.items():
            r = await mine.post(f"{URL}/{path}", data=data, headers=HX)
            assert r.status_code == 404, path
        before = (await mine.get("/dashboard")).text
        assert 'data-qa="home-cards"' in before and 'home-next.js"></script>' not in before
        assert "hx-root" not in before
    finally:
        await mine.aclose()


async def test_shadow_is_beside_the_present_home_and_on_takes_its_place(hub, c):
    old = (await c.get("/dashboard")).text
    assert 'data-qa="home-cards"' in old and 'id="hx-root"' not in old
    page = (await c.get(URL)).text
    assert 'id="hx-root"' in page and 'data-qa="v3-say"' in page and "home-next.js" in page
    assert "style=" not in page and "<script>" not in page
    hub.app.state.settings.board = "on"
    on = (await c.get("/dashboard")).text
    assert 'id="hx-root"' in on and 'data-qa="home-cards"' not in on
    assert (await c.get(URL)).status_code == 200
    # one pair of buttons on Work, and its New project opens the form that Home's button opens
    work = (await c.get("/dashboard/work")).text
    assert 'data-qa="work-projects"' in work and 'id="newp"' not in work and 'id="newt"' not in work
    assert 'class="t-btn primary" data-drawer="/dashboard/home-next/project/new"' in work


@pytest.mark.guard
async def test_every_press_is_listed_here():
    from hub.console import home_next_router

    posts = {
        r.path.removeprefix(f"{URL}/")
        for r in home_next_router.router.routes
        if isinstance(r, APIRoute) and "POST" in (r.methods or set())
    }
    assert posts == set(PRESSES)


# ---- who may
async def test_nobody_but_his_own_session_gets_in_or_presses(hub, c):
    visitor = client(hub.app)
    other = await agents.create_permanent(
        hub.db, "test", id="adm", kind="sdk_worker", tier="owner", scopes=["admin", "hub:read"], allow_owner=True
    )  # fmt: skip
    adm = client(hub.app)
    try:
        assert (await adm.post("/dashboard/login", data={"token": other.token})).status_code == 303
        for path in READS:
            assert (await visitor.get(URL + path, headers=HX)).status_code in (303, 401), path
            assert (await adm.get(URL + path, headers=HX)).status_code == 403, path
        for path, data in PRESSES.items():
            assert (await visitor.post(f"{URL}/{path}", data=data, headers=HX)).status_code == 401
            r = await adm.post(f"{URL}/{path}", data=data, headers=HX)
            assert r.status_code == 403, path
            # his session, but not from this page
            assert (await c.post(f"{URL}/{path}", data=data)).status_code == 403, path
            r = await c.post(f"{URL}/{path}", data=data, headers={**HX, "Origin": "https://evil.example"})  # fmt: skip
            assert r.status_code == 403, path
    finally:
        await visitor.aclose()
        await adm.aclose()


# ---- the page
async def test_an_empty_hub_says_so(hub, c):
    page = await get(c, "/body")
    assert "No decisions open." in page and "Nothing new to approve." in page
    whole = await get(c)  # the two New buttons stand above what is redrawn
    assert rows(page) == [] and "New project" in whole and "New task" in whole
    assert "No projects here." in await get(
        c, "/body", **{"X-Home-Part": "work"}
    )  # item 37: on Work


async def test_new_task_opens_the_form_and_its_script_is_on_the_page(hub, c):
    """Without the script the form would post as a plain page: no files, no words when it is refused."""
    page = await get(c)
    link = re.search(r'id="go-newt" data-go-page="/dashboard/work" data-go-drawer="([^"]+)"', page)
    work = (await c.get("/dashboard/work")).text  # item 37: the form opens there
    assert (
        link and "/dashboard/static/newtask.js" in work and "/dashboard/static/newtask.js" in page
    )
    form = await c.get(link[1], headers=HX)
    assert form.status_code == 200 and "data-newtask" in form.text


async def test_a_question_is_the_title_and_the_panel_reads_in_order(hub, c):
    await project(hub, "P1", "Subscription clean-up", owners=("sage",), domain="Personal",
                  done_when="Every subscription is kept on purpose.", due=iso(now() + timedelta(hours=1)),
                  summary="Going through what you pay for")  # fmt: skip
    ask = await question(
        hub, kind="decide", points=["You last opened it in October."], effects=["Kept a year.", "Stops today."],
        otherwise="It renews today.", look=["The renewal email"], steps=["Open it", "Read it"],
        links=["https://example.com/bill", "/dashboard/work"],
    )  # fmt: skip
    page = await get(c, "/body")
    key = f"ask:{ask}"
    assert key in rows(page)
    row = plain(page.split(f'data-key="{key}"')[1].split('data-qa="ny-row"')[0].split("</div>")[0])
    assert "Renew the tool?" in row and "Subscription clean-up" in row and "sage" in row and "Due " in row  # fmt: skip
    assert "Decide" in row
    p = await panel(c, key)
    assert parts(p) == ["project", "crew", "know", "look", "steps", "answer"]
    text = plain(p)
    for want in (
        "Subscription clean-up", "Personal", "Every subscription is kept on purpose.", "Going through what you pay for",
        "Written by Haiku, the sorter", "You last opened it in October.",
        "As sage", "The renewal email", "Open it", "Let it renew", "Kept a year.", "Cancel it", "Stops today.",
        "If you do nothing: It renews today.", "applies at",
    ):  # fmt: skip
        assert want in text, want
    assert 'aria-label="Ask something, or answer in your own words"' in p
    assert 'href="https://example.com/bill"' in p and 'href="/dashboard/work"' in p
    assert "Open the project" in text


async def test_an_old_question_opens_with_what_the_hub_knows(hub, c):
    ask = await question(hub)
    p = await panel(c, f"ask:{ask}")
    text = plain(p)
    assert parts(p) == ["project", "crew", "answer"]
    assert "Not part of a project." in text and "Asked you this" in text
    assert "Let it renew" in text and "Cancel it" in text and "If you do nothing:" in text
    assert 'name="text"' in p  # a free answer, always


async def test_a_task_that_waits_is_a_row_with_its_forms(hub, c):
    from tests.console.test_needs_card import card_task, setup

    await setup(hub)
    review = await card_task(hub, "Three briefs", state="review", poster="ayman")
    answer = await card_task(hub, "Name", reason="1. Which name? \n2. Which day?")
    do = await card_task(hub, "Sign in", reason="Sign in once on the Mac.")
    page = await get(c, "/body")
    assert {f"task:{review}", f"task:{answer}", f"task:{do}"} <= set(rows(page))
    text = plain(page)
    assert "Is “Three briefs” ready?" in text and "See steps" in text
    for mid, want, buttons in (
        (review, "Your answer", ("approve", "changes")),
        (answer, "Which day?", ("answer",)),
        (do, "When you’re done", ("done",)),
    ):
        p = await panel(c, f"task:{mid}")
        assert want in plain(p), want
        assert re.findall(r'name="action" value="(\w+)"', p) == list(buttons)
        assert re.search(r'<textarea[^>]*name="note"', p) and "Snooze" in p and "Dismiss" in p


async def test_an_agents_messages_are_a_row(hub, c):
    from tests.console.test_calm import dm

    await hub.make("pal")
    await dm(hub, "pal", 2, make=False)
    page = await get(c, "/body")
    assert "agent:pal" in rows(page)
    p = await panel(c, "agent:pal")
    assert parts(p) == ["project", "crew", "know", "answer"] and 'name="text"' in p


async def test_a_project_without_an_owner_waits_to_be_assigned(hub, c):
    async with hub.db.write() as cx:
        cur = await cx.execute("SELECT id FROM domains WHERE name='Personal'")
        personal = (await cur.fetchone())["id"]
    await domains.change_owners(hub.db, owner_ctx(), personal, "add", domains.Owner("agent", "atlas"), now())  # fmt: skip
    await project(hub, "P2", "Book the dentist", domain="Personal", found_by="sorter")
    page = await get(c, "/body")
    assert "assign:P2" in rows(page) and "Who should take “Book the dentist”?" in plain(page)
    assert "Needs an owner" in plain(await get(c, "/body", **{"X-Home-Part": "work"}))
    p = await panel(c, "assign:P2")
    text = plain(p)
    assert "Who should take it?" in text and "Owns Personal." in text and "Nobody starts on it." in text  # fmt: skip
    assert hidden(p, project="P2", owner="agent:atlas")
    assert 'id="om-pa-P2"' in p  # then the menu
    assert p.index('value="agent:atlas"') < p.index('id="om-pa-P2"')


def owner_ctx() -> AuthContext:
    return AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"hub:read", "hub:send", "admin"}), "t")  # fmt: skip


async def test_every_row_says_when_it_was_sent_with_date_and_12_hour_time(hub, c):
    """His ask of 30 Dec 2026: the date and the time on every row, in his zone, also when it was today."""
    today = datetime.now(UTC).replace(second=0, microsecond=0)
    await project(hub, "P8", "Book the dentist")
    await project(hub, "P9", "Fix the gate")
    ask = await question(hub)
    async with hub.db.write() as cx:
        await cx.execute("UPDATE goals SET created_at='2026-07-04T02:05:00.000Z' WHERE id='P8'")
        await cx.execute("UPDATE goals SET created_at=? WHERE id='P9'", (iso(today),))
        await cx.execute("UPDATE owner_asks SET created_at='2026-01-05T18:30:00.000Z' WHERE id=?", (ask,))  # fmt: skip
    page = await get(c, "/body")
    found = {
        key: plain(page.split(f'data-key="{key}"')[1].split("</button>")[0])
        for key in ("assign:P8", "assign:P9", f"ask:{ask}")
    }
    assert re.search(
        r"Sent Jul 3(, 2026)?, 9:05 PM CT", found["assign:P8"]
    )  # his evening, not UTC's next day
    assert re.search(r"Sent Jan 5(, 2026)?, 12:30 PM CT", found[f"ask:{ask}"])
    assert f"Sent {timefmt.at12(iso(today))}" in found["assign:P9"]  # today has its date too
    assert page.count('data-qa="ny-sent-at"') == len(rows(page))


async def test_sent_is_the_time_of_what_the_row_shows(hub, c):
    """Review of eng1: not an older item of the same agent, not a later note on the card, and a project row has a time too."""
    from tests.console.test_calm import dm
    from tests.console.test_needs_card import card_task, setup

    async def update(mid: str, state: str, at: str, **more: Any) -> None:
        up, _ = await add_message(hub, "eng-a", room="room-tm", body=f"task {state}", kind="task_update")  # fmt: skip
        data = json.dumps({"task": mid, "state": state, **more})
        async with hub.db.write() as cx:
            await cx.execute("UPDATE messages SET thread_root=?, data=?, created_at=? WHERE id=?", (mid, data, at, up))  # fmt: skip

    await setup(hub)
    review = await card_task(hub, "Three briefs", state="review", poster="ayman")
    await update(review, "review", "2026-02-01T18:00:00.000Z")  # an earlier round
    await update(review, "working", "2026-02-02T18:00:00.000Z")
    await update(review, "review", "2026-02-03T18:00:00.000Z")
    await update(
        review, "review", "2026-02-04T18:00:00.000Z", note="reassigned"
    )  # nothing new for him
    do = await card_task(hub, "Sign in", reason="Sign in once on the Mac.")
    room = await dm(hub, "eng-a", 2, make=False)
    await project(hub, "G1", "Asks", owners=("sage",))
    await project(hub, "G2", "Hands in", owners=("sage",))
    async with hub.db.write() as cx:
        await cx.execute("UPDATE task_blockers SET created_at='2026-03-01T18:00:00.000Z' WHERE task_id=?", (do,))  # fmt: skip
        await cx.execute("UPDATE messages SET created_at='2026-03-05T18:00:00.000Z' WHERE room_id=?", (room,))  # fmt: skip
        await cx.execute("UPDATE messages SET created_at='2026-03-06T18:00:00.000Z' WHERE seq=(SELECT MAX(seq) FROM messages WHERE room_id=?)", (room,))  # fmt: skip
        await cx.execute("INSERT INTO goal_questions(id, goal_id, version, asked_by, questions, asked_at) VALUES ('q1','G1',1,'sage','[]','2026-04-01T17:00:00.000Z')")  # fmt: skip
        await cx.execute("INSERT INTO goal_reports(id, goal_id, version, reporter, items, summary, at) VALUES ('r1','G2',1,'sage','[]','s','2026-04-02T17:00:00.000Z')")  # fmt: skip
    page = await get(c, "/body")
    sent = {
        key: re.search(r"Sent (\w+ \d+)(?:, \d+)?, 12:00 PM CT", plain(page.split(f'data-key="{key}"')[1].split("</button>")[0]))
        for key in rows(page)
    }  # fmt: skip
    days = {key.rsplit(":", 1)[0] if key.startswith("directive") else key: m and m[1] for key, m in sent.items()}  # fmt: skip
    assert days[f"task:{review}"] == "Feb 3"
    assert days[f"task:{do}"] == "Mar 1"
    assert (
        days["agent:eng-a"] == "Mar 6"
    )  # the newest message is the title; the blocker of 1 March has its own row
    assert (days["directive:G1"], days["directive:G2"]) == ("Apr 1", "Apr 2")
    assert page.count('data-qa="ny-sent-at"') == len(rows(page))


async def test_an_unclear_project_is_only_in_needs_you(hub, c):
    await project(hub, "P3", "A deck due Friday", unclear=True, summary="Could be one of two.")
    page = await get(c, "/body")
    assert "assign:P3" in rows(page) and "No project yet" in plain(page)
    assert 'id="pr-P3"' not in page


async def test_projects_done_tasks_filter_and_coming_up(hub, c):
    await project(hub, "A1", "Alpha", owners=("atlas",), due=iso(now() + timedelta(days=2)))
    await project(hub, "B1", "Beta", owners=("sage",))
    await project(hub, "C1", "Gamma", owners=("sage",), status="done")
    mid, _ = await add_message(hub, "ayman", kind="task", task=True, body="Book the flights")
    assert mid
    page = await get(c, "/body")
    text = plain(
        await get(c, "/body", **{"X-Home-Part": "work"})
    )  # item 37: the projects are on Work
    assert "Alpha" in text and "Beta" in text and "Done: 1" in text
    assert "Tasks without a project: 1" in text and "Book the flights" in text
    assert "Coming up" in plain(page)
    mine = await get(c, "/body", **{"X-Home-Owner": "agent:sage", "X-Home-Part": "work"})
    assert 'id="pr-B1"' in mine and 'id="pr-A1"' not in mine and "Owner: sage" in plain(mine)
    nobody = await get(c, "/body", **{"X-Home-Owner": "agent:nobody", "X-Home-Part": "work"})
    assert "All owners" in nobody and 'id="pr-A1"' in nobody


async def test_hostile_words_are_data(hub, c):
    big = EVIL + "\u202e" + "x" * 20000
    await project(hub, "E1", EVIL, owners=("sage",), summary=EVIL, done_when=big, due="2027-01-05")
    await project(hub, "E2", EVIL + "\u200b")
    ask = await question(hub, text=EVIL, points=[EVIL], look=[EVIL], steps=[EVIL], otherwise=EVIL,
                         effects=[EVIL, "ok"])  # fmt: skip
    async with hub.db.write() as cx:  # what an earlier or a broken writer could have left
        await cx.execute(
            "UPDATE ask_details SET links=? WHERE ask_id=?",
            (
                json.dumps(
                    [
                        "javascript:alert(1)",
                        "http://evil.example",
                        "//evil.example",
                        "/dashboard/../x",
                        'https://a.example/"><script>',
                    ]
                ),
                ask,
            ),  # fmt: skip
        )
    await hub.make("pal")
    await add_message(hub, "system", room="room-ops", kind="system", body=EVIL + " notice " * 1500)
    pages = [
        await get(c, "/body"), await panel(c, f"ask:{ask}"), await panel(c, "assign:E2"),
        await get(c, "/project/E1"), await get(c, "/project/E1?tab=messages"),
        await get(c, "/project/E1?tab=history"), await get(c, "/project/E1?tab=files"),
    ]  # fmt: skip
    for page in pages:
        assert "<img" not in page and "<script" not in page and "\u202e" not in page
        for href in re.findall(r'href="([^"]*)"', page):
            assert href.startswith(("/dashboard", "https://", "#", "/os/")), href
        assert len(page) < 120_000


async def test_the_project_panel_and_its_tabs(hub, c):
    await project(hub, "P1", "Alpha", owners=("sage",), domain="Personal", done_when="It works.")
    p = await get(c, "/project/P1")
    text = plain(p)
    for want in ("Alpha", "No tasks yet", "Owner", "Working on it", "Domain", "Deadline", "Done when", "It works.",
                 "Why it’s here", "Tasks", "Files", "Messages", "History", "Mark done", "Delete", "Keep",
                 "sage is told to stop."):  # fmt: skip
        assert want in text, want
    assert re.search(r'<div id="hx-sure"[^>]* hidden>', p)  # it asks once, shut until Delete
    for tab, want in (("files", "No files yet."), ("messages", "Message sage"), ("history", "Nothing yet.")):  # fmt: skip
        got = await get(c, f"/project/P1?tab={tab}")
        assert want in got or want in plain(got), tab
    assert "no longer there" in await get(c, "/project/nope")
    assert "no longer waiting" in await get(c, "/ask/task%3Anope")


async def test_the_new_project_panel(hub, c):
    p = await get(c, "/project/new")
    text = plain(p)
    for want in ("What do you want done?", "Domain", "Personal", "Business › Tenure", "Whoever owns the domain",
                 "sage", "Start project", "Cancel"):  # fmt: skip
        assert want in text, want


async def sorted_one(hub, rid: str, **kw: Any) -> None:
    row = {"id": rid, "batch_id": "b", "source_id": "s", "thread_id": "t", "outside_ids": '["m1"]', "verdict": "skip",
           "summary": "An advert", "why": "nothing to do", "sure": 1, "at": iso(now()), "sorted_at": iso(now()),
           "sender": EVIL} | kw  # fmt: skip
    async with hub.db.write() as c:
        await c.execute(
            f"INSERT INTO sort_results({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
        )  # fmt: skip


async def test_bring_back_what_was_skipped(hub, c):
    await sorted_one(hub, "R1")
    page = await get(c, "/body")
    assert 'id="bb-R1"' in page and "Skipped today: 1" in plain(page) and EVIL not in page
    assert "nothing to do. From" in plain(page)
    r = await c.post(f"{URL}/bring-back", data={"result": "R1"}, headers=HX)
    assert r.status_code == 200 and "Sorting is on trial" in plain(r.text)
    assert "Skipped today" not in plain(r.text)
    again = await c.post(f"{URL}/bring-back", data={"result": "R1"}, headers=HX)
    assert again.status_code == 409 and "it was not skipped" in plain(again.text)


async def test_the_same_next_time(hub, c):
    await project(hub, "P1", "Lease")
    async with hub.db.write() as w:
        await w.execute("UPDATE project_info SET found_by='sorter' WHERE goal_id='P1'")
    await sorted_one(hub, "R1", verdict="task", project_id="P1", landed=1)
    [personal] = [d.id for d in await _tree(hub) if d.path == "Personal"]
    r = await c.post(f"{URL}/domain", data={"project": "P1", "domain": personal}, headers=HX)
    assert r.status_code == 200
    assert "Messages like this go under Personal from now on." in plain(r.text)  # nothing to press
    [x] = await hub.db.fetchall("SELECT * FROM sort_examples WHERE active=1")
    assert (x["domain_id"], x["project_id"]) == (personal, "P1")
    [change] = re.findall(r'name="change" value="([^"]+)"', r.text)
    r = await c.post(f"{URL}/undo", data={"change": change}, headers=HX)
    assert r.status_code == 200 and "Undone." in plain(r.text)
    assert await hub.db.fetchall("SELECT * FROM sort_examples WHERE active=1") == []


async def test_his_own_project_asks_nothing(hub, c):
    await project(hub, "P1", "Lease")
    [personal] = [d.id for d in await _tree(hub) if d.path == "Personal"]
    r = await c.post(f"{URL}/domain", data={"project": "P1", "domain": personal}, headers=HX)
    assert "from now on" not in plain(r.text)


async def _tree(hub) -> list[domains.Domain]:
    async with hub.db.write() as w:
        return await domains.tree(w)


async def unseed(hub) -> None:
    """As the live hub is: no domains, and never seeded (the fixture seeds)."""
    async with hub.db.write() as w:
        for table in ("domain_owners", "board_categories"):
            await w.execute(f"DELETE FROM {table}")  # noqa: S608
        await w.execute("DELETE FROM domains WHERE parent_id IS NOT NULL")
        await w.execute("DELETE FROM domains")
        await w.execute("DELETE FROM hub_state WHERE key=?", (domains.SEEDED_KEY,))


async def test_the_domain_pickers_are_filled_without_a_visit_to_owners(hub, c):
    async def count() -> int:
        return len(await hub.db.fetchall("SELECT id FROM domains WHERE parent_id IS NULL"))

    await unseed(hub)
    assert await count() == 0
    for url in ("", "/project/new"):
        assert (await c.get(URL + url)).status_code == 200, url
        assert await count() == 5, url
        async with hub.db.write() as w:  # as if he deleted one: it does not come back
            await w.execute(
                "DELETE FROM domains WHERE id=(SELECT id FROM domains WHERE parent_id IS NULL LIMIT 1)"
            )
        assert (await c.get(URL + url)).status_code == 200
        assert await count() == 4, url
        await unseed(hub)  # a hub that never seeded, for the next way in


async def test_the_new_project_panel_alone_seeds_and_an_off_board_writes_nothing(hub, c):
    await unseed(hub)
    hub.app.state.settings.board = "off"
    assert (await c.get(URL + "/project/new")).status_code == 404
    assert await hub.db.fetchall("SELECT id FROM domains") == []
    hub.app.state.settings.board = "shadow"
    page = (await c.get(URL + "/project/new")).text
    assert await hub.db.fetchone("SELECT 1 FROM domains WHERE parent_id IS NULL")
    first = (
        await hub.db.fetchone("SELECT name FROM domains WHERE parent_id IS NULL ORDER BY position")
    )["name"]
    assert html_lib.escape(first) in page


async def test_the_files_tab_lists_what_the_projects_tasks_carry(hub, c, tmp_path, monkeypatch):
    from hub.messages import attachments

    monkeypatch.setattr(attachments, "attachments_root", lambda settings: tmp_path / "attachments")
    made = await c.post(URL + "/project/new", headers=HX, data={"name": "Garden"})
    assert made.status_code == 200, made.text
    pid = (await hub.db.fetchone("SELECT id FROM goals WHERE title='Garden'"))["id"]
    tab = f"{URL}/project/{pid}?tab=files"
    assert "No files yet." in (await c.get(tab)).text

    async def add(title: str, name: str) -> str:
        r = await c.post(
            "/dashboard/work/tasks",
            headers=HX,
            data={"project": pid, "title": title},
            files=[("files", (name, b"words", "text/plain"))],
        )
        assert r.status_code == 200, r.text
        return r.json()["id"]

    await add("Plant the beds", "plan.txt")
    gone = await add("Taken back", "gone.txt")
    assert (await c.post(f"/dashboard/work/tasks/{gone}/undo", headers=HX)).status_code == 200
    await add(EVIL, "<b>x</b>.txt")
    page = (await c.get(tab)).text
    assert "No files yet." not in page and "plan.txt" in page and "Plant the beds" in page
    assert "gone.txt" not in page and "<img src=x" not in page and "<b>x</b>" not in page
    href = re.findall(r'href="(/dashboard/attachments/[^"]+)"', page)
    assert len(href) == 2 and (await c.get(href[-1])).content == b"words"


async def test_both_owner_pickers_offer_the_same_people_and_grey_the_ones_from_outside(hub):
    for name in ("builder", "redteam"):
        await hub.make(name)
    await hub.make("spectre", tier="external")
    c = await login(hub)
    async with hub.db.write() as db:
        await db.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')"
        )
    new = (await c.get("/dashboard/home-next/project/new")).text
    assert 'value="agent:builder"' in new and "agent:redteam" not in new
    assert 'value="agent:spectre" disabled>spectre (cannot take tasks yet)' in new
    async with hub.db.write() as db:
        offered = {x.id for x in await domains.choices(db, datetime.now(UTC))}
    assert "builder" in offered and "spectre" not in offered  # no check of owners takes it
    menu = (await c.get("/dashboard/board/owners")).text
    assert "cannot take tasks yet" in menu and "agent:redteam" not in menu


async def test_the_phones_words_are_fetched_by_a_phone_and_not_sent_with_the_page(hub, c):
    from hub.console import stream_view

    await project(hub, "x", "Xylophone")
    await stream_view.choose(hub.db, True)
    await stream_view.choose(hub.db, True, stream_view.PHONE_KEY)
    page = await get(c)
    theirs = 'id="ph-data" hidden data-say'
    assert 'id="ph"' in page and theirs not in page and "data-card=" not in page
    # New project and New task stand in the phone's header and open the same forms on Work
    assert 'id="ph-new"' in page and 'data-go-drawer="/dashboard/home-next/project/new"' in page
    assert 'data-go-drawer="/dashboard/work/tasks/new"' in page
    assert theirs in await get(c, "/phone") and theirs not in await get(c, "/body")
    await stream_view.choose(hub.db, False, stream_view.PHONE_KEY)
    assert "data-off" in await get(c, "/phone") and 'id="ph"' not in await get(c)


# ---- the phone's card
async def card(c, key: str) -> str:
    return await get(c, f"/card/{quote(key, safe='')}")


async def test_a_question_with_something_to_look_at_is_not_answered_from_the_card(hub, c):
    await project(hub, "P1", "Subscription clean-up", owners=("sage",), domain="Personal")
    plain_one = await question(hub)
    for details in ({"look": ["The renewal email"]}, {"steps": ["Open it"]}, {"links": ["https://example.com/bill"]}):  # fmt: skip
        who = "atlas" if "links" in details else "sage"  # an agent may have three open
        ask = await question(hub, who, text=f"Renew the tool, {next(iter(details))}?", **details)
        page = await card(c, f"ask:{ask}")
        assert "/dashboard/home-next/answer" not in page and "Read and answer" in page, details
    assert "/dashboard/home-next/answer" in await card(c, f"ask:{plain_one}")


async def test_sending_work_back_from_the_card_opens_the_place_for_the_note(hub, c):
    from tests.console.test_needs_card import card_task, setup

    await setup(hub)
    await card_task(hub, "Three briefs", state="review", poster="ayman")
    key = next(k for k in rows(await get(c, "/body")) if k.startswith("task:"))
    page = await card(c, key)
    assert 'value="approve"' in page and 'value="changes"' not in page
    assert "Send back" in page and "data-drawer" in page


async def test_a_refused_owner_on_the_card_says_why_on_the_card(hub, c):
    await project(hub, "x", "Xylophone", owners=("atlas",))  # given away meanwhile
    r = await c.post(
        f"{URL}/give",
        data={"project": "x", "owner": "agent:sage"},
        headers={**HX, "x-home-card": "assign%3Ax"},
    )
    assert r.status_code in (404, 409) and r.headers["HX-Retarget"] == "#ph-card"
    assert 'class="ph-c' in r.text and "Not done:" in r.text


def test_a_first_choice_is_marked_only_when_something_speaks_for_it():
    menu = {"groups": [{"rows": [("team:a", "Alpha", True), ("team:b", "Beta", True)]}]}
    plain = stream_view.likely({"choices": [], "menu": menu}, set())
    assert [(t["name"], t["sure"]) for t in plain] == [("Alpha", False), ("Beta", False)]
    idle = stream_view.likely({"choices": [], "menu": menu}, {"Beta"})
    assert (idle[0]["name"], idle[0]["sure"]) == ("Beta", True)
    owns = stream_view.likely({"choices": [{"key": "team:a", "name": "Alpha", "why": "Owns Sheds."}]}, set())  # fmt: skip
    assert owns[0]["sure"]
