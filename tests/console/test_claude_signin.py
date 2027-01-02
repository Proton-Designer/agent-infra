"""SIGNIN-FROM-HUB, the hub's half: the "Claude accounts" block, the routes a machine's supervisor asks, and that the code is
handed out once and found nowhere. The supervisor is played by requests with its own token."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hub import claude_signin
from hub.agents import service as agents
from hub.console import agents as agent_view
from hub.console import answerable, home, home_next_view, needs_card
from hub.delivery import queue, signed_out
from hub.teams import status as tstatus
from tests.console.test_board_settings import put
from tests.console.test_console import login
from tests.console.test_teams_db import make_team

pytestmark = pytest.mark.asyncio

AT = "/dashboard/accounts/mini/main"
HOST = "/v1/hosts/mini/signins"
HX = {"HX-Request": "true"}
LINK = "https://claude.ai/oauth/authorize?code=true&state=LINK-STATE-123"
CODE = "SECRETcode-4711#SECRETstate-0815"


def iso(days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat(timespec="seconds")


def account(label: str = "main", days: float = 20, signed_in: bool = True, **more) -> dict:
    return {"account": label, "name": f"Max {label}", "signed_in": signed_in,
            "first_end": iso(days - 3), "last_end": iso(days), **more}  # fmt: skip


async def make(hub, agent_id: str, scopes: list[str], machine: str | None = "mini", tier="local"):
    return await agents.create_permanent(
        hub.db, "test", id=agent_id, kind="claude_code", tier=tier, scopes=scopes, machine=machine
    )


async def report(hub, headers, accounts: list | None, host: str = "mini") -> None:
    metrics = {"cores": 12, "services": {"down": []}} | (
        {} if accounts is None else {"accounts": accounts}
    )
    r = await hub.client.put(
        f"/v1/machines/{host}/metrics", headers=headers, json={"metrics": metrics}
    )
    assert r.status_code == 200, r.text


@pytest.fixture
async def sup(hub) -> dict[str, str]:
    made = await make(hub, "team-provisioner", ["hub:read", "hub:teams", "hub:provision"])
    headers = hub.h(made.token)
    await report(hub, headers, [account()])
    return headers


@pytest.fixture
async def c(hub, sup) -> httpx.AsyncClient:
    await put(hub, "board_mode", "on")
    return await login(hub)


def attempt_of(text: str) -> str:
    found = re.search(r'name="a" value="([^"]+)"|\?a=([^"&]+)', text)
    assert found, text
    return found.group(1) or found.group(2)


def state_of(text: str) -> str:
    found = re.search(r'data-state="(\w+)"', text)
    assert found, text
    return found.group(1)


async def press(c, what: str, **data: str) -> str:
    r = await c.post(f"{AT}/{what}", data=data, headers=HX)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.text


async def fragment(c, a: str = "") -> str:
    r = await c.get(f"{AT}/signin", params={"a": a} if a else None, headers=HX)
    assert r.status_code == 200, r.text
    return r.text


async def asked(hub, sup) -> list[dict]:
    r = await hub.client.get(HOST, headers=sup)
    assert r.status_code == 200, r.text
    return r.json()


async def said(hub, sup, a: str, **body) -> int:
    return (await hub.client.post(f"{HOST}/{a}", headers=sup, json=body)).status_code


async def everything_stored(db) -> str:
    """Every row of every table."""
    tables = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    out = []
    for t in tables:
        out += [repr(tuple(r)) for r in await db.fetchall(f'SELECT * FROM "{t["name"]}"')]
    return "\n".join(out)


async def test_the_whole_way_and_the_code_is_nowhere(hub, sup, c, caplog):
    caplog.set_level(logging.DEBUG)
    page = (await c.get("/dashboard/setup")).text
    assert "Claude accounts" in page and "Max main" in page and "Sign in again" in page

    text = await press(c, "signin")
    a = attempt_of(text)
    assert state_of(text) == "starting" and 'hx-trigger="every 2s"' in text
    assert await asked(hub, sup) == [{"id": a, "account": "main", "want": "start"}]
    assert await said(hub, sup, a, state="link", link=LINK) == 200
    text = await fragment(c, a)
    assert state_of(text) == "link" and "LINK-STATE-123" in text
    assert "hx-trigger" not in text, "a refresh would wipe what he is typing"
    assert await asked(hub, sup) == [{"id": a, "account": "main", "want": "wait"}]

    text = await press(c, "code", a=a, code=f"  {CODE}\n")
    assert state_of(text) == "checking" and "SECRET" not in text
    assert await asked(hub, sup) == [{"id": a, "account": "main", "want": "code", "code": CODE}]
    assert await asked(hub, sup) == [{"id": a, "account": "main", "want": "wait"}], "once only"
    assert await said(hub, sup, a, state="link", link=LINK) == 200  # a late repeat changes nothing
    assert state_of(await fragment(c, a)) == "checking"
    assert await said(hub, sup, a, state="restarting") == 200
    assert "Bringing its agents back" in await fragment(c, a)
    assert (
        await said(hub, sup, a, state="done", until=iso(30), back=["agent-x"], not_back=[]) == 200
    )
    text = await fragment(c, a)
    assert state_of(text) == "done" and "Everyone is back." in text and "Signed in until" in text
    assert "LINK-STATE" not in text and "ca-status" not in text  # the old end date is not repeated
    assert await asked(hub, sup) == []
    assert await said(hub, sup, a, state="failed") == 404

    pages = [
        (await c.get(p)).text for p in ("/dashboard/setup", "/dashboard", "/dashboard/activity")
    ]
    kept = await everything_stored(hub.db)
    for where in (*pages, kept, caplog.text):
        assert "SECRET" not in where and "LINK-STATE" not in where
    assert "claude.signin.code" in kept  # that he did it is on record, what he pasted is not


async def test_a_code_the_cli_refuses_to_read_asks_again(hub, sup, c):
    a = attempt_of(await press(c, "signin"))
    await said(hub, sup, a, state="link", link=LINK)
    text = await press(c, "code", a=a, code="two words")
    assert state_of(text) == "link" and "does not look like the code" in text
    assert (await asked(hub, sup))[0]["want"] == "wait"
    await press(c, "code", a=a, code="nohash")
    await asked(hub, sup)
    await said(hub, sup, a, state="link", error="That code is not complete.")  # the same link
    text = await fragment(c, a)
    assert (
        state_of(text) == "link" and "That code is not complete." in text and "nohash" not in text
    )
    await press(c, "code", a=a, code=CODE)
    assert (await asked(hub, sup))[0]["code"] == CODE


async def test_a_failure_is_said_and_he_can_start_again(hub, sup, c):
    a = attempt_of(await press(c, "signin"))
    await said(hub, sup, a, state="failed", error="<b>Claude</b> refused the code.")
    text = await fragment(c, a)
    assert state_of(text) == "failed" and "&lt;b&gt;Claude" in text and "Sign in again" in text
    assert attempt_of(await press(c, "signin")) != a


async def test_two_presses_are_one_attempt_and_cancel_ends_it(hub, sup, c):
    a = attempt_of(await press(c, "signin"))
    assert attempt_of(await press(c, "signin")) == a
    assert len(await asked(hub, sup)) == 1
    text = await press(c, "cancel", a="someone-elses")
    assert len(await asked(hub, sup)) == 1
    text = await press(c, "cancel", a=a)
    assert "The old sign-in is as it was." in text and state_of(text) == "none"
    assert await asked(hub, sup) == []
    assert await said(hub, sup, a, state="link", link=LINK) == 404


async def test_it_ends_after_ten_minutes_and_a_restart_forgets_it(hub, sup, c):
    at = [1000.0]
    hub.app.state.signins = claude_signin.Attempts(lambda: at[0])
    a = attempt_of(await press(c, "signin"))
    await said(hub, sup, a, state="link", link=LINK)
    at[0] += claude_signin.TTL_S
    assert await asked(hub, sup) == []
    text = await press(c, "code", a=a, code=CODE)
    assert state_of(text) == "failed" and "more than 10 minutes" in text
    assert await said(hub, sup, a, state="done") == 404
    a = attempt_of(await press(c, "signin"))
    hub.app.state.signins = claude_signin.Attempts()  # what a hub restart leaves
    assert "the hub restarted" in await fragment(c, a)
    assert "gone" in await press(c, "code", a=a, code=CODE)
    assert await said(hub, sup, a, state="link", link=LINK) == 404


async def test_the_restarts_get_their_own_time_and_may_leave_a_note(hub, sup, c):
    at = [1000.0]
    hub.app.state.signins = claude_signin.Attempts(lambda: at[0])
    a = attempt_of(await press(c, "signin"))
    await said(hub, sup, a, state="link", link=LINK)
    at[0] += claude_signin.TTL_S - 10  # he took his time
    await press(c, "code", a=a, code=CODE)
    await said(hub, sup, a, state="restarting")
    at[0] += 240
    note = "Jarvis was restarted with a new conversation."
    assert await said(hub, sup, a, state="done", error=note, back=["jarvis"]) == 200
    text = await fragment(c, a)
    assert state_of(text) == "done" and note in text


@pytest.mark.parametrize(
    "link",
    [
        "http://claude.ai/oauth/authorize",
        "https://claude.ai.evil.example/x",
        "https://evil.example/?https://claude.ai",
        "https://claude.ai@evil.example/x",
        "https://evil.example\\@claude.ai/x",
        "javascript:alert(1)",
        None,
    ],
)
async def test_only_claudes_own_link_is_shown(hub, sup, c, link):
    a = attempt_of(await press(c, "signin"))
    await said(hub, sup, a, state="link", link=link)
    text = await fragment(c, a)
    assert state_of(text) == "failed" and "not Claude" in text and "evil" not in text


async def test_only_his_own_session_and_a_press_needs_the_header(hub, sup, c):
    assert (await c.post(f"{AT}/signin")).status_code == 403  # no HX-Request: a cross-site form
    assert (
        await c.post(f"{AT}/signin", headers={**HX, "Origin": "https://evil.example"})
    ).status_code == 403
    # an agent, whatever it was given (the owner tier is Ayman's alone), with its token as the cookie or as a bearer
    made = await make(hub, "agent-x", ["hub:read", "hub:send", "hub:teams"])
    theirs = httpx.AsyncClient(transport=c._transport, base_url=str(c.base_url))  # noqa: SLF001
    for cookie in c.cookies.jar:
        theirs.cookies.set(cookie.name, made.token)
    for method, path in (("post", "signin"), ("post", "code"), ("post", "cancel"), ("get", "signin")):  # fmt: skip
        r = await theirs.request(method, f"{AT}/{path}", headers=HX)
        assert r.status_code in (401, 403), (path, r.status_code)
    r = await hub.client.post(f"{AT}/signin", headers={**hub.h(made.token), **HX})
    assert r.status_code == 401
    await theirs.aclose()
    assert hub.app.state.signins.listing("mini") == []


async def test_only_that_machines_supervisor_asks_and_reports(hub, sup, c):
    a = attempt_of(await press(c, "signin"))
    plain = hub.h((await make(hub, "plain", ["hub:read", "hub:send"])).token)
    other = hub.h((await make(hub, "prov2", ["hub:read", "hub:provision"], "macbook")).token)
    for who in (plain, other):
        assert (await hub.client.get(HOST, headers=who)).status_code == 403
        assert await said(hub, who, a, state="link", link=LINK) == 403
    assert (await hub.client.get(HOST)).status_code == 401
    # another machine's supervisor cannot reach it through its own path either
    r = await hub.client.post(
        f"/v1/hosts/macbook/signins/{a}", headers=other, json={"state": "done"}
    )
    assert r.status_code == 404
    assert (await hub.client.get("/v1/hosts/macbook/signins", headers=other)).json() == []


async def test_accounts_come_from_the_report_and_keep_nothing_else(hub, sup, c):
    await report(hub, sup, [account(email="who@example.com", organisation="Acme"), "x", {"account": "../x"}])  # fmt: skip
    row = await hub.db.fetchone("SELECT metrics FROM machines WHERE host='mini'")
    assert "example.com" not in row["metrics"] and "Acme" not in row["metrics"]
    await report(hub, sup, None)  # a supervisor that has not looked yet: what was known stays
    assert "Max main" in (await c.get("/dashboard/setup")).text
    assert (await c.post("/dashboard/accounts/mini/other/signin", headers=HX)).status_code == 404
    await report(hub, sup, [])
    assert "Max main" not in (await c.get("/dashboard/setup")).text


async def test_a_quiet_machine_cannot_start(hub, sup, c):
    async with hub.db.write() as con:
        await con.execute("UPDATE machines SET last_report_at='2026-01-01T00:00:00.000Z'")
    text = await press(c, "signin")
    assert "is not reporting" in text and state_of(text) == "none"


def needs(page: str) -> tuple[int, int]:
    """(the number on "Needs you", the number in the pill at the top)."""
    card = re.search(r'data-qa="needs-count">(\d+)<', page)
    assert card, "no Needs you count on the page"
    return int(card.group(1)), needs_pill(page)


def needs_pill(page: str) -> int:
    pill = re.search(r'id="pill-needs">(\d+)<', page)
    assert pill, "no Needs you pill on the page"
    return int(pill.group(1))


async def test_a_due_login_is_counted_in_needs_you_once(hub, sup, c):
    quiet = (await c.get("/dashboard")).text
    assert 'data-qa="signin-due"' not in quiet
    base = needs(quiet)[0]
    await report(hub, sup, [account(days=5.5), account("b", signed_in=False)])
    home = (await c.get("/dashboard")).text
    assert home.count('data-qa="signin-due"') == 2 and needs(home) == (base + 2, base + 2)
    assert "not signed in" in home and "ends soon" in home
    assert "/dashboard/setup#claude-accounts" in home
    assert needs_pill((await c.get("/dashboard/setup")).text) == base + 2  # the same on every page


async def test_the_needs_you_counts_follow_a_finished_sign_in_without_a_reload(hub, sup, c):
    base = needs_pill((await c.get("/dashboard/setup")).text)
    await report(hub, sup, [account(days=1)])
    assert needs_pill((await c.get("/dashboard/setup")).text) == base + 1
    a = attempt_of(await press(c, "signin"))
    assert "hx-swap-oob" not in await fragment(c, a)
    await said(hub, sup, a, state="done", until=iso(30))
    text = await fragment(c, a)
    assert f'id="pill-needs" hx-swap-oob="true">{base}<' in text
    for badge in ("nav-needs", "tab-needs"):
        found = re.search(rf'id="{badge}"[^>]*>(\d+)<', text)
        assert found and int(found[1]) == base


async def test_the_button_is_loud_only_when_something_is_due(hub, sup, c):
    assert 'class="ca-btn" hx-post' in (await c.get("/dashboard/setup")).text
    await report(hub, sup, [account(days=4)])
    assert 'class="ca-btn primary" hx-post' in (await c.get("/dashboard/setup")).text
    a = attempt_of(await press(c, "signin"))
    await said(hub, sup, a, state="done", until=iso(30))
    text = await fragment(c, a)  # the machine's report is still the old one
    assert 'class="ca-btn" hx-post' in text
    assert 'data-qa="signin-due"' not in (await c.get("/dashboard")).text


async def test_a_signed_out_agent_is_said_on_its_row_and_to_the_sender(hub, sup, c):
    await make(hub, "bob", ["hub:read", "hub:send"])
    await signed_out.mark(hub.db, "bob", False)
    got = await queue.delivery(hub.db, "bob", 1)
    assert got["state"] == "queued" and "signed out" in got["note"]
    cards = await agent_view.agent_cards(hub.db)
    flags = {
        x["id"]: [f["label"] for f in x["flags"]]
        for d in cards["devices"]
        for x in d["agents"] + d["sessions"]
    }
    assert "signed out" in flags["bob"] and "signed out" not in flags["team-provisioner"]
    await signed_out.mark(hub.db, "bob", True)
    assert "signed out" not in (await queue.delivery(hub.db, "bob", 1)).get("note", "")


OUT = "Signed out: the Claude account Max main on mini. Its agents cannot work until you sign in again: in the hub, open Claude accounts and tap Sign in again."


async def tell(hub, who, text: str = OUT, **data) -> None:
    """The supervisor's message, as hub_teams/signins.py sends it."""
    said = {"kind": "claude_signin", "host": "mini", "account": "main", **data}
    r = await hub.client.post(
        "/v1/dm/ayman/messages", headers=who, json={"body": text, "data": said}
    )
    assert r.status_code in (200, 201), r.text


async def asks(hub) -> list[str]:
    """What the phone's widget and the morning message ask him."""
    card = await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC))
    found = await answerable.split(hub.db, "ayman", card["rows"])
    return [r["title"] for r in found.answer]


async def ago(hub, minutes: int) -> None:
    """Everything he was written is this old."""
    at = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec="milliseconds")
    async with hub.db.write() as con:
        await con.execute("UPDATE messages SET created_at=?", (at.replace("+00:00", "Z"),))


@pytest.fixture
async def writer(hub) -> dict[str, str]:
    """The supervisor with leave to write to him, as on a real machine."""
    made = await make(hub, "prov-w", ["hub:read", "hub:send", "hub:teams", "hub:provision"])
    return hub.h(made.token)


async def test_a_sign_out_is_one_item_with_its_button_and_goes_by_itself(hub, writer, c):
    base = needs((await c.get("/dashboard")).text)[0]
    await report(hub, writer, [account(signed_in=False)])
    await tell(hub, writer)
    page = (await c.get("/dashboard")).text
    assert needs(page) == (base + 1, base + 1)
    assert page.count('data-qa="signin-due"') == 1 and "cannot work until" not in page
    assert any("Signed out" in x for x in await asks(hub))  # no row there: the message is it

    a = attempt_of(await press(c, "signin"))
    await said(hub, writer, a, state="done", until=iso(30))
    page = (await c.get("/dashboard")).text  # before the machine's next report
    assert needs(page) == (base, base) and "cannot work until" not in page
    hub.app.state.signins = claude_signin.Attempts()
    await report(hub, writer, [account(days=30)])
    await ago(hub, minutes=10)
    page = (await c.get("/dashboard")).text
    assert needs(page) == (base, base) and "cannot work until" not in page
    assert await asks(hub) == []


async def test_the_message_stays_when_no_row_says_it(hub, writer, c):
    await tell(hub, writer)  # the machine's list still says "signed in", from before the message
    assert "cannot work until" in (await c.get("/dashboard")).text
    await tell(hub, writer, "Signed out: another one. It cannot work until then.", account="gone")
    await ago(hub, minutes=10)
    page = (await c.get("/dashboard")).text
    assert "another one" in page and "cannot work until you" not in page


async def test_a_home_without_the_row_keeps_the_message(hub, writer, c):
    await put(hub, "board_mode", "off")
    await report(hub, writer, [account(signed_in=False)])
    await tell(hub, writer)
    card = await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC), on_home=True)
    assert any("cannot work until" in r["title"] for r in card["rows"])


async def test_what_is_about_an_agent_stays(hub, writer, c):
    await report(hub, writer, [account(signed_in=False)])
    await tell(hub, writer, "bob on mini is still signed out. Look at it, please.", agent="bob")
    await tell(hub, writer)  # newer: it must not become the title
    page = (await c.get("/dashboard")).text
    assert "bob on mini is still signed out" in page and "cannot work until" not in page
    assert page.count('data-qa="signin-due"') == 1


async def test_a_team_without_a_sign_in_says_signed_out(hub, sup, c):
    await make_team(c)
    async with hub.db.write() as con:
        await con.execute("UPDATE teams SET status='running'")
    team = (await hub.db.fetchone("SELECT id FROM teams"))["id"]

    async def words() -> tuple[str, str]:
        ctx: Any = SimpleNamespace(agent_id="ayman", tier="owner")
        v: Any = SimpleNamespace(h=await home.build(hub.db, hub.app.state, ctx), rows=[])
        page = (await c.get(f"/dashboard/work/teams/{team}")).text
        pill = re.search(r'class="t-pill p-(\w+)" title', page)
        assert pill, page[:400]
        return home_next_view.team_cards(v)[0]["word"], pill[1]

    assert await words() == ("Idle", "idle")
    member = (await hub.db.fetchone("SELECT agent_id FROM team_members LIMIT 1"))["agent_id"]
    await signed_out.mark(hub.db, member, False)  # its last turn failed: before the account is seen
    assert await words() == ("Signed out", "signed_out")
    await signed_out.mark(hub.db, member, True)
    await report(hub, sup, [account(), account("b", signed_in=False)])  # not the team's account
    assert await words() == ("Idle", "idle")
    await report(hub, sup, [account(signed_in=False)])
    assert await words() == ("Signed out", "signed_out")
    a = attempt_of(await press(c, "signin"))
    await said(hub, sup, a, state="done", until=iso(30))
    assert await words() == ("Idle", "idle")


async def test_signed_out_beside_the_other_words():
    def says(states: list[str], out: str, down: dict | None = None, status: str = "running") -> str:
        return tstatus.derive(status, states, None, down, out)["label"]

    assert says(["busy"], "all") == "Signed out"  # nobody can work on that account
    assert says(["busy"], "some") == "Working" and says(["idle"], "some") == "Signed out"
    assert says(["paused"], "all") == "Paused"
    assert says([], "all", {"label": "MacBook"}) == "Down"
    assert says([], "all", status="stopped") == "Stopped"
