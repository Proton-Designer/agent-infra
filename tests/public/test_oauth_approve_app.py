"""Approving a NEW chat app works the first time (item 32): the kind comes from where the app's code goes, read and send are ticked
as it asked, a later change reaches the chat names behind it, and a waiting request stands on Home."""

# ruff: noqa: F811  (the `rig` fixture comes from the sign-in tests)
from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from hub.agents import personas
from hub.agents import service as agents
from hub.console import home_next_view
from tests.console.test_console import HX, login
from tests.public.test_oauth import CHALLENGE, ORIGIN, Rig, rig  # noqa: F401

APPS = {
    "claude_app": "https://claude.ai/api/mcp/auth_callback",
    "chatgpt": "https://chatgpt.com/connector_platform_oauth_redirect",
    "gemini": "https://oauth-redirect.googleusercontent.com/r/some-project",
    "perplexity": "https://www.perplexity.ai/rest/connections/oauth_callback",
}
UNKNOWN = "https://tools.example.net/callback"
SECRETS: dict[str, str] = {}  # request id -> what only the waiting browser page knows


async def ask(r: Rig, redirect: str, scope: str | None = "hub:read hub:send") -> tuple[str, str]:
    """A new app registers itself and asks to connect, through the public routes: (request id, client id)."""
    made = await r.client.post(
        "/oauth/register",
        json={
            "client_name": "Some app",
            "redirect_uris": [redirect],
            "token_endpoint_auth_method": "none",
        },
    )
    assert made.status_code == 201, made.text
    client_id = made.json()["client_id"]
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "s", "scope": scope,
              "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": f"{ORIGIN}/mcp"}  # fmt: skip
    got = await r.client.get(
        "/oauth/authorize", params={k: v for k, v in params.items() if v is not None}
    )
    assert got.status_code == 200, got.text
    row = await r.hub.db.fetchone("SELECT id FROM oauth_requests WHERE client_id=?", (client_id,))
    SECRETS[row["id"]] = got.text.split('data-secret="')[1].split('"')[0]
    return row["id"], client_id


async def form(c: Any, rid: str) -> dict[str, Any]:
    """What one press of Approve on the page's own form would send."""
    page = (await c.get("/dashboard/fragments/oauth")).text
    part = page.split(f'hx-post="/dashboard/oauth/{rid}/approve"')[1].split("</form>")[0]
    chosen = re.search(r"<option selected>([a-z_]+)</option>", part)
    return {
        "scope": re.findall(r'name="scope" value="([^"]+)" checked', part),
        "kind": chosen[1] if chosen else "",
    }


async def press(c: Any, rid: str, data: dict[str, Any]) -> str:
    got = await c.post(f"/dashboard/oauth/{rid}/approve", data=data, headers=HX)
    assert got.status_code == 200, got.text
    return got.text


async def connected(r: Rig, client_id: str) -> tuple[str, str, set[str]]:
    row = await r.hub.db.fetchone(
        "SELECT a.id, a.kind, a.scopes FROM oauth_grants g JOIN agents a ON a.id=g.agent_id WHERE g.client_id=?",
        (client_id,),
    )
    assert row, "no agent for this app"
    return row["id"], row["kind"], set(json.loads(row["scopes"]))


async def rights(r: Rig, agent_id: str) -> set[str]:
    row = await r.hub.db.fetchone("SELECT scopes FROM agents WHERE id=?", (agent_id,))
    return set(json.loads(row["scopes"]))


@pytest.mark.parametrize("kind", APPS)
async def test_one_press_makes_each_app_itself_with_what_it_asked_of_read_and_send(rig, kind):
    rid, client_id = await ask(rig, APPS[kind])
    c = await login(rig.hub)
    data = await form(c, rid)
    assert data == {"scope": ["hub:read", "hub:send"], "kind": kind}
    await press(c, rid, data)
    _, made, scopes = await connected(rig, client_id)
    assert made == kind and {"hub:read", "hub:send"} <= scopes and "hub:tasks" not in scopes


async def test_an_unknown_app_gets_no_kind_and_approve_asks_for_one(rig):
    rid, client_id = await ask(rig, UNKNOWN)
    c = await login(rig.hub)
    data = await form(c, rid)
    assert data["kind"] == ""
    assert "choose which app this is" in await press(c, rid, data)
    assert "choose which app this is" in await press(
        c, rid, {"scope": data["scope"]}
    )  # no kind sent at all: the server says no
    still = await rig.hub.db.fetchone("SELECT status FROM oauth_requests WHERE id=?", (rid,))
    assert still["status"] == "pending"
    assert not await rig.hub.db.fetchone(
        "SELECT 1 FROM oauth_grants WHERE client_id=?", (client_id,)
    )
    await press(c, rid, data | {"kind": "gemini"})
    assert (await connected(rig, client_id))[1] == "gemini"


@pytest.mark.parametrize(
    ("asked", "ticked"),
    [
        ("hub:read", ["hub:read"]),
        ("hub:send", ["hub:send"]),
        ("hub:read hub:send hub:tasks brain:read admin", ["hub:read", "hub:send"]),
        ("openid", ["hub:read"]),
        (None, ["hub:read"]),
    ],
)
async def test_only_read_and_send_are_ever_ticked_for_the_app(rig, asked, ticked):
    rid, _ = await ask(rig, APPS["chatgpt"], asked)
    assert (await form(await login(rig.hub), rid))["scope"] == ticked


async def test_only_the_exact_code_host_counts_as_gemini(rig):
    rid, _ = await ask(rig, "https://evil.oauth-redirect.googleusercontent.com/r/x")
    assert (await form(await login(rig.hub), rid))["kind"] == ""


async def test_signing_in_again_ticks_what_the_connection_holds_not_what_the_app_asks(rig):
    rid, client_id = await ask(rig, APPS["chatgpt"])
    c = await login(rig.hub)
    await press(
        c, rid, {"scope": ["hub:read", "hub:tasks"], "kind": "chatgpt"}
    )  # he takes send away, and gives tasks
    again, _ = await ask_again(rig, client_id, APPS["chatgpt"])
    data = await form(c, again)
    assert data == {"scope": ["hub:read", "hub:tasks"], "kind": "chatgpt"}
    await press(c, again, data)
    assert "hub:send" not in (await connected(rig, client_id))[2]


async def test_a_later_change_of_read_and_send_reaches_the_names_and_nothing_else_does(rig):
    rid, client_id = await ask(rig, APPS["claude_app"], "hub:read")
    c = await login(rig.hub)
    await press(c, rid, await form(c, rid))
    door = (await connected(rig, client_id))[0]
    code = parse_qs(urlsplit((await rig.poll(rid, SECRETS[rid]))["redirect"]).query)["code"][
        0
    ]  # the app takes its token
    assert (
        await rig.exchange(code, client_id=client_id, redirect_uri=APPS["claude_app"])
    ).status_code == 200
    await personas.create(rig.hub.db, "ayman", "kitchen-plans", door)
    assert "hub:send" not in await rights(rig, "kitchen-plans")
    db = rig.hub.db
    await agents.change_scopes(db, "ayman", door, ["hub:send", "hub:tasks"], grant=True)
    after = await rights(rig, "kitchen-plans")
    assert "hub:send" in after and "hub:tasks" not in after
    await agents.change_scopes(db, "ayman", door, ["hub:send"], grant=False)
    assert "hub:send" not in await rights(rig, "kitchen-plans")
    # approving the same app again, with send ticked, reaches the name too
    rid2, secret_client = await ask_again(rig, client_id, APPS["claude_app"])
    await press(c, rid2, {"scope": ["hub:read", "hub:send"], "kind": "claude_app"})
    assert secret_client == client_id and "hub:send" in await rights(rig, door)
    assert "hub:send" in await rights(rig, "kitchen-plans")
    assert await rights(rig, "kitchen-plans") <= await rights(rig, door)
    assert not {"admin", "owner:view"} & await rights(rig, "kitchen-plans")


async def ask_again(r: Rig, client_id: str, redirect: str) -> tuple[str, str]:
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": "s", "scope": "hub:read hub:send",
              "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": f"{ORIGIN}/mcp"}  # fmt: skip
    got = await r.client.get("/oauth/authorize", params=params)
    assert got.status_code == 200, got.text
    row = await r.hub.db.fetchone(
        "SELECT id FROM oauth_requests WHERE client_id=? AND status='pending'", (client_id,)
    )
    return row["id"], client_id


async def home(c: Any) -> str:
    got = await c.get("/dashboard")
    assert got.status_code == 200
    return got.text


async def test_a_waiting_request_stands_on_home_until_it_is_answered_or_runs_out(rig):
    async with rig.hub.db.write() as w:
        await w.execute(
            "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','2027-01-02')"
        )
    c = await login(rig.hub)
    assert "connect" not in (await home(c)).lower().split("<main")[-1]
    rid, _ = await ask(rig, APPS["chatgpt"])
    assert "chatgpt.com wants to connect" in await home(c)
    await ask(rig, UNKNOWN)
    assert "2 requests to connect wait for you" in await home(c)
    async with rig.hub.db.write() as w:
        await w.execute(
            "UPDATE oauth_requests SET expires_at='2000-01-01T00:00:00.000Z' WHERE id!=?", (rid,)
        )
    # asked of the row itself: a page load may tidy ran-out requests away first, and the row must not count on that
    view: Any = SimpleNamespace(db=rig.hub.db)
    rows = await home_next_view._connects(view)  # noqa: SLF001
    assert [x["title"] for x in rows] == ["chatgpt.com wants to connect"]
    assert "chatgpt.com wants to connect" in await home(c)  # the other one ran out
    await c.post(f"/dashboard/oauth/{rid}/deny", headers=HX)
    page = await home(c)
    assert "wants to connect" not in page and "requests to connect" not in page
