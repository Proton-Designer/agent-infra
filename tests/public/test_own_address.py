# ruff: noqa: F811
"""An agent that is already here gets an address of its own (/a/<slug>/mcp) and keeps everything: a persona behind a shared connector,
and an agent on a plain connector. Until the owner retires it the old way in works as before; nobody but him can move or retire."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hub.agents import personas
from hub.agents import service as agents
from hub.config import get_settings
from hub.console.agents import CUT_OFF_SQL
from hub.delivery import unread
from hub.messages import system_posts
from hub.oauth import families, service, slots
from tests.at_once import at_once
from tests.public.connector import local, on  # noqa: F401  (fixture)
from tests.public.test_cloud_slots import auto_rig, signin  # noqa: F401  (fixture)
from tests.public.test_oauth import GEMINI_CB, MCP_HDR, ORIGIN, register
from tests.public.test_oauth_auto_approve import CHATGPT, CHATGPT_CB, CLAUDE, CLAUDE_CB


@pytest.fixture(autouse=True)
def personas_on(auto_rig, on):
    """After the rig: the hub sets the switch from its settings when it starts."""


APPS = {"chatgpt": (CHATGPT, CHATGPT_CB), "claude_app": (CLAUDE, CLAUDE_CB)}
HX = {"HX-Request": "true"}


async def tool(rig: Any, path: str, tok: dict, name: str, **args: Any) -> tuple[bool, Any]:
    """(did it work, the answer or the error text) of one tool call on this address, as the app makes it."""
    r = await rig.client.post(
        path,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
        headers={"Authorization": f"Bearer {tok['access_token']}", **MCP_HDR},
    )
    if r.status_code != 200:
        return False, r.status_code
    text = r.text
    if r.headers["content-type"].startswith("text/event-stream"):
        text = next(x[6:] for x in text.splitlines() if x.startswith("data: ") and len(x) > 10)
    res = json.loads(text)["result"]
    said = res["content"][0]["text"]
    return (False, said) if res.get("isError") else (True, json.loads(said))


async def refresh(rig: Any, tok: dict, client: str) -> Any:
    return await rig.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": client,
        },
    )


async def app(rig: Any, kind: str) -> tuple[str, str]:
    if kind == "gemini":  # it registers itself anew each time it is added
        return (await register(rig)).json()["client_id"], GEMINI_CB
    return APPS[kind]


async def sign(rig: Any, kind: str, path: str = "/mcp", approve: bool | None = None) -> dict:
    client, cb = await app(rig, kind)
    ask = kind == "gemini" if approve is None else approve
    tok = await signin(rig, ORIGIN + path, client, cb, approve=ask, kind=kind)
    return tok | {"client": client}


async def agent_at(rig: Any, client: str, slot: str = "") -> str:
    row = await rig.hub.db.fetchone(
        "SELECT agent_id FROM oauth_grants WHERE client_id=? AND slot=?", (client, slot)
    )
    return row["agent_id"]


async def shape(rig: Any, kind: str) -> dict[str, Any]:
    """An agent as it speaks today. chatgpt: the persona `malachi` behind a shared connector, beside `alfred`. The others: the agent of
    a plain connector."""
    old = await sign(rig, kind)
    door = await agent_at(rig, old["client"])
    if kind != "chatgpt":
        return {"kind": kind, "id": door, "old": old, "say": {}, "door": door}
    for name in ("malachi", "alfred"):
        await personas.create(rig.hub.db, "ayman", name, door)
    return {
        "kind": kind,
        "id": "malachi",
        "old": old,
        "say": {"persona": "malachi"},
        "door": door,
    }


async def state(rig: Any, slug: str) -> dict[str, Any]:
    [got] = await slots.listing(rig.hub.db, ORIGIN, slug=slug)
    return got


async def moved(rig: Any, a: dict, *, call: bool = True, retire: bool = False) -> tuple[str, dict]:
    """The address made, signed in on, and by default called through."""
    slug = (await slots.create_for(rig.hub.db, "ayman", a["id"]))["slug"]
    new = await sign(rig, a["kind"], f"/a/{slug}/mcp", approve=True)
    if call:
        assert (await tool(rig, f"/a/{slug}/mcp", new, "whoami", **a["say"]))[0]
    if retire:
        await slots.finish_move(rig.hub.db, "ayman", slug)
    return slug, new


async def everything(rig: Any, agent_id: str) -> dict[str, Any]:
    """What must survive a move. Not the reading marks: the test reads."""
    db = rig.hub.db
    row = await db.fetchone(
        "SELECT id, kind, trust_tier, scopes, wake, contact_policy, passport_no, purpose, created_at, revoked_at"
        " FROM agents WHERE id=?",
        (agent_id,),
    )
    rooms = await db.fetchall(
        "SELECT room_id, role, notify, joined_at FROM members WHERE agent_id=? ORDER BY room_id",
        (agent_id,),
    )
    said = await db.fetchall(
        "SELECT id FROM messages WHERE sender_id=? ORDER BY seq LIMIT 1", (agent_id,)
    )
    tasks = await db.fetchall(
        "SELECT message_id, state FROM tasks WHERE assignee_id=?", (agent_id,)
    )
    return {k: [dict(r) for r in v] for k, v in
            {"agent": [row], "rooms": rooms, "said": said, "tasks": tasks}.items()}  # fmt: skip


async def owner_lines(rig: Any) -> list[str]:
    return [
        r["body"]
        for r in await rig.hub.db.fetchall(
            "SELECT body FROM messages WHERE room_id=? AND json_extract(data,'$.alert') LIKE 'oauth-%' ORDER BY seq",
            (system_posts.OWNER_ROOM,),
        )
    ]


# ---------------------------------------------------------------- the whole move
@pytest.mark.parametrize("kind", ["chatgpt", "gemini", "claude_app"])
async def test_a_move_keeps_everything_and_the_old_way_works_until_it_is_retired(auto_rig, kind):
    rig, a = auto_rig, await shape(auto_rig, kind)
    tenure = await local(rig)
    ok, sent = await tool(
        rig, "/mcp", a["old"], "send", to_agent="tenure", text="hello", **a["say"]
    )
    assert ok, sent
    task = await rig.private.post(
        "/v1/dm/" + a["id"] + "/messages", headers=tenure, json={"body": "a card"}
    )
    assert task.status_code == 201, task.text
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET wake=?, scopes=? WHERE id=?",
            (
                '{"type": "none"}',
                json.dumps(["brain:read", "hub:read", "hub:send", "hub:tasks"]),
                a["id"],
            ),
        )
        await c.execute(
            "INSERT INTO tasks(message_id, assignee_id, title, updated_at) VALUES (?,?,'a card','t')",
            (task.json()["id"], a["id"]),
        )
    before = await everything(rig, a["id"])
    assert before["tasks"] and before["rooms"] and before["said"]

    slug = (await slots.create_for(rig.hub.db, "ayman", a["id"]))["slug"]
    address = f"/a/{slug}/mcp"

    async def old_way() -> tuple[bool, Any]:
        return await tool(rig, "/mcp", a["old"], "whoami", **a["say"])

    assert (await old_way())[1]["id"] == a["id"]
    assert (await state(rig, slug))["state"] == "made"
    new = await sign(rig, kind, address, approve=True)
    assert (await state(rig, slug))["state"] == "signed_in"
    assert (await refresh(rig, a["old"], a["old"]["client"])).status_code == 200  # it renews too
    with pytest.raises(slots.SlotError, match="not yet"):
        await slots.finish_move(rig.hub.db, "ayman", slug)

    # what waited unread waits on the new address as well, and once read it is read
    ok, got = await tool(rig, address, new, "read_inbox", **a["say"])
    assert ok and [m["content"] for m in got["messages"]] == ["a card"], got
    assert (await state(rig, slug))["state"] == "works"
    assert await everything(rig, a["id"]) == before

    await slots.finish_move(rig.hub.db, "ayman", slug)
    assert await everything(rig, a["id"]) == before
    ok, me = await tool(rig, address, new, "whoami", **a["say"])
    assert ok and me["id"] == a["id"] and (await state(rig, slug))["state"] == "done"
    ok, got = await tool(
        rig, address, new, "get_history", room=before["rooms"][-1]["room_id"], **a["say"]
    )
    assert ok, got
    ok, why = await old_way()
    assert not ok, why
    assert why == 401 if kind != "chatgpt" else f"{ORIGIN}{address}" in why
    again = await refresh(rig, new, new["client"])
    assert (await tool(rig, address, again.json(), "whoami"))[1]["id"] == a["id"]
    assert await owner_lines(rig) == []


async def test_a_moved_persona_is_an_ordinary_agent_and_its_messages_say_so(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    tenure = await local(rig)
    slug, new = await moved(rig, a)

    async def seen(path: str, tok: dict) -> dict:
        await tool(rig, path, tok, "send", to_agent="tenure", text=path, **a["say"])
        got = (await rig.private.get("/v1/inbox?wait=0", headers=tenure)).json()["messages"]
        [mine] = [m for m in got if m["content"] == path]
        return mine["from"]

    # while both ways are open the hub never claims that a message came through the agent's own address
    for path, tok in (("/mcp", a["old"]), (f"/a/{slug}/mcp", new)):
        assert (await seen(path, tok))["persona_of"] == a["door"]
    await slots.finish_move(rig.hub.db, "ayman", slug)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE messages SET body='x' WHERE body LIKE '/a/%'")
    who = await seen(f"/a/{slug}/mcp", new)
    assert who["via"] == f"chatgpt.com /a/{slug}" and "persona_of" not in who
    row = await rig.hub.db.fetchone("SELECT parent_id, display_name FROM agents WHERE id='malachi'")
    assert (row["parent_id"], row["display_name"]) == (None, "malachi")


async def test_revoking_the_shared_connector_later_does_not_take_the_moved_agent_along(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, new = await moved(rig, a, retire=True)
    await service.revoke_connection(rig.hub.db, "ayman", a["door"])
    assert (await tool(rig, f"/a/{slug}/mcp", new, "whoami"))[0]
    row = await rig.hub.db.fetchone("SELECT revoked_at FROM agents WHERE id='alfred'")
    assert row["revoked_at"]  # who stayed behind it went with it, as before


# ---------------------------------------------------------------- the app registers itself anew; several devices
async def test_an_app_that_registers_itself_anew_stays_the_same_agent_with_the_same_rights(
    auto_rig,
):
    """Gemini: another client id each time it is added. The approval form does not decide again what the agent may do."""
    rig, a = auto_rig, await shape(auto_rig, "gemini")
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET scopes=? WHERE id=?", ('["hub:read", "hub:send"]', a["id"])
        )
    slug, first = await moved(rig, a, retire=True)
    client, cb = await app(rig, "gemini")
    assert client != first["client"]
    await rig.client.get(
        "/oauth/authorize",
        params=rig.params(client_id=client, redirect_uri=cb, resource=f"{ORIGIN}/a/{slug}/mcp"),
    )
    [asked] = await service.pending(rig.hub.db)
    assert a["id"] in asked["speaks_as"] and asked["keeps"] == ["hub:read", "hub:send"]
    await service.approve(rig.hub.db, "ayman", asked["id"], ["hub:read"], "claude_app")
    row = await rig.hub.db.fetchone("SELECT kind, scopes FROM agents WHERE id=?", (a["id"],))
    assert (row["kind"], json.loads(row["scopes"])) == ("gemini", ["hub:read", "hub:send"])
    assert await agent_at(rig, client, slug) == a["id"]
    assert (await tool(rig, f"/a/{slug}/mcp", first, "whoami"))[0]


async def test_claude_with_one_client_id_for_every_connector_and_device(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "claude_app")
    laptop_old = await sign(rig, "claude_app")
    slug, phone = await moved(rig, a)
    laptop = await sign(rig, "claude_app", f"/a/{slug}/mcp", approve=True)
    for tok in (a["old"], laptop_old):
        assert (await tool(rig, "/mcp", tok, "whoami"))[1]["id"] == a["id"]
    # the device that proved it signs out: what the other one has not shown yet is not taken for shown
    await rig.client.post("/oauth/revoke", data={"token": phone["refresh_token"]})
    assert (await state(rig, slug))["state"] == "signed_in"
    assert (await tool(rig, f"/a/{slug}/mcp", laptop, "whoami"))[0]
    await slots.finish_move(rig.hub.db, "ayman", slug)
    for tok in (a["old"], laptop_old):
        assert await tool(rig, "/mcp", tok, "whoami") == (False, 401)
        assert (await refresh(rig, tok, CLAUDE)).status_code == 400
    assert (await tool(rig, f"/a/{slug}/mcp", laptop, "whoami"))[1]["id"] == a["id"]
    # the plain connector, still in the app and signed in again, is somebody else
    chat = await sign(rig, "claude_app")
    assert (await tool(rig, "/mcp", chat, "whoami"))[1]["id"] != a["id"]
    assert await owner_lines(rig) == []


# ---------------------------------------------------------------- a wrong chat, before and after
async def test_on_the_shared_connector_the_moved_name_is_refused_and_nothing_happens(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    tenure = await local(rig)
    slug, new = await moved(rig, a, retire=True)
    await rig.private.post("/v1/dm/malachi/messages", headers=tenure, json={"body": "for malachi"})
    for name, args in (
        ("read_inbox", {}),
        ("send", {"to_agent": "tenure", "text": "as malachi"}),
        ("whoami", {}),
    ):
        for asked in ("malachi", " Malachi "):
            ok, why = await tool(rig, "/mcp", a["old"], name, persona=asked, **args)
            assert not ok and f"{ORIGIN}/a/{slug}/mcp" in why, why
    assert not await rig.hub.db.fetchone("SELECT 1 FROM messages WHERE body='as malachi'")
    row = await rig.hub.db.fetchone(
        "SELECT COUNT(*) AS n FROM audit_log WHERE agent_id=? AND json_extract(detail,'$.ok')=0"
        " AND json_extract(detail,'$.error')='moved'",
        (a["door"],),
    )
    assert row["n"] == 6
    # its mail is still unread for the real one, and the other chats behind the connector notice nothing
    ok, got = await tool(rig, f"/a/{slug}/mcp", new, "read_inbox")
    assert [m["content"] for m in got["messages"]] == ["for malachi"]
    assert (await tool(rig, "/mcp", a["old"], "whoami", persona="alfred"))[1]["id"] == "alfred"
    assert (await tool(rig, "/mcp", a["old"], "whoami"))[1]["connector_id"] == a["door"]
    with pytest.raises(personas.PersonaError):  # nor can the name be made again behind it
        await personas.create(rig.hub.db, "ayman", "malachi", a["door"])


async def test_an_address_of_its_own_speaks_for_nobody_else(auto_rig):
    """The new connector switched on in another agent's chat: that chat names itself, is refused, and the owner sees it."""
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, new = await moved(rig, a, call=False)
    ok, why = await tool(rig, f"/a/{slug}/mcp", new, "whoami", persona="alfred")
    assert not ok and "malachi's own" in why and "switch this connector off" in why
    got = await state(rig, slug)
    assert (got["state"], got["other"]) == ("signed_in", "alfred")  # that proved nothing
    with pytest.raises(slots.SlotError):
        await slots.finish_move(rig.hub.db, "ayman", slug)
    # a chat that names nobody is this agent to the hub, as on any own address. It does not count as the agent's own chat
    ok, me = await tool(rig, f"/a/{slug}/mcp", new, "whoami")
    assert ok and me["id"] == "malachi"
    assert (await state(rig, slug))["state"] == "unnamed"
    with pytest.raises(slots.SlotError, match="without saying which agent"):
        await slots.finish_move(rig.hub.db, "ayman", slug)
    assert (await tool(rig, f"/a/{slug}/mcp", new, "whoami", persona="malachi"))[0]
    assert (await state(rig, slug))["state"] == "works"


async def test_no_connectors_sign_in_opens_another_address(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, new = await moved(rig, a)
    other, theirs = await moved(rig, a | {"id": "alfred", "say": {"persona": "alfred"}})
    for path, tok in (
        ("/mcp", new),
        (f"/a/{slug}/mcp", a["old"]),
        (f"/a/{slug}/mcp", theirs),
        (f"/a/{other}/mcp", new),
        (f"/a/{slug}/brain/mcp", new),
    ):
        assert await tool(rig, path, tok, "whoami") == (False, 401) or "brain" in path, path
    r = await rig.private.get(
        "/v1/inbox", headers={"Authorization": f"Bearer {new['access_token']}"}
    )
    assert r.status_code == 401


async def test_the_first_sign_in_is_always_the_owners_to_approve(auto_rig):
    """claude.ai and ChatGPT are approved without him elsewhere, and all their users share one client id: whoever knows the address
    would be this agent."""
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug = (await slots.create_for(rig.hub.db, "ayman", "malachi"))["slug"]
    r = await rig.client.get(
        "/oauth/authorize",
        params=rig.params(
            client_id=CLAUDE, redirect_uri=CLAUDE_CB, resource=f"{ORIGIN}/a/{slug}/mcp"
        ),
    )
    assert "Waiting for approval" in r.text
    [asked] = await service.pending(rig.hub.db)
    assert (
        asked["wrong_app"] and asked["slot_kind"] == "chatgpt" and "malachi" in asked["speaks_as"]
    )
    assert (await state(rig, slug))["state"] == "waiting"
    with pytest.raises(service.OAuthError):  # nor by a second path to the same approval
        await service.auto_approve(rig.hub.db, asked["id"], "claude_app")
    await service.deny(rig.hub.db, "ayman", asked["id"])
    assert (await state(rig, slug))["state"] == "made"
    assert (await tool(rig, "/mcp", a["old"], "whoami", persona="malachi"))[0]


# ---------------------------------------------------------------- half-finished
async def test_a_sign_in_that_ends_in_the_middle_leaves_the_old_way_and_alarms_nobody(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, new = await moved(rig, a)
    await rig.client.post("/oauth/revoke", data={"token": new["refresh_token"]})
    got = await state(rig, slug)
    assert got["state"] == "ended" and got["moving"]
    with pytest.raises(slots.SlotError):
        await slots.finish_move(rig.hub.db, "ayman", slug)
    assert (await tool(rig, "/mcp", a["old"], "whoami", persona="malachi"))[0]
    assert await owner_lines(rig) == []
    assert await rig.hub.db.fetchall(CUT_OFF_SQL) == []
    # and the other way round: the shared connector goes, its own address still works
    back = await sign(rig, "chatgpt", f"/a/{slug}/mcp", approve=True)
    await rig.client.post("/oauth/revoke", data={"token": a["old"]["refresh_token"]})
    assert {r["agent_id"] for r in await rig.hub.db.fetchall(CUT_OFF_SQL)} == {a["door"], "alfred"}
    who = await rig.hub.db.fetchone("SELECT * FROM agents WHERE id='malachi'")
    assert "no sign-in" not in await unread.cause(rig.hub.db, who, "2026-01-01T00:00:00Z")
    await rig.client.post("/oauth/revoke", data={"token": back["refresh_token"]})
    assert "malachi" in {r["agent_id"] for r in await rig.hub.db.fetchall(CUT_OFF_SQL)}


@pytest.mark.parametrize("kind", ["chatgpt", "claude_app"])
@pytest.mark.parametrize("target", ["id", "door"])
async def test_revoke_in_the_middle_ends_the_agent_at_once_on_both_ways(auto_rig, kind, target):
    """Something is wrong: one press ends it, with nothing to finish or to close first. The question before it says what it ends."""
    rig, a = auto_rig, await shape(auto_rig, kind)
    slug, new = await moved(rig, a)
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    panel = (await rig.private.get("/dashboard/fragments/oauth")).text
    asked = next(x for x in panel.split("<button") if f"connections/{a[target]}/revoke" in x)
    assert "It cannot be undone" in asked
    if a[target] == a["id"]:
        assert "on its old connection and on its new address" in asked and "Close this" in asked
    else:
        assert "and with it: alfred, malachi" in asked
    r = await rig.private.post(f"/dashboard/oauth/connections/{a[target]}/revoke", headers=HX)
    assert r.status_code == 200 and "invalid_request" not in r.text
    assert await tool(rig, f"/a/{slug}/mcp", new, "whoami", **a["say"]) == (False, 401)
    assert not (await tool(rig, "/mcp", a["old"], "whoami", **a["say"]))[0]
    assert (await refresh(rig, new, new["client"])).status_code == 400
    assert (await state(rig, slug))["state"] == "revoked"
    # nor does the next sign-in bring it back
    client, cb = await app(rig, kind)
    page = await rig.client.get(
        "/oauth/authorize",
        params=rig.params(client_id=client, redirect_uri=cb, resource=f"{ORIGIN}/a/{slug}/mcp"),
    )
    assert "Waiting for approval" in page.text


@pytest.mark.parametrize("kind", ["chatgpt", "claude_app"])
async def test_closing_takes_only_the_new_address(auto_rig, kind):
    rig, a = auto_rig, await shape(auto_rig, kind)
    slug, new = await moved(rig, a)
    # a sign-in that he approved a moment ago and whose code is still on its way
    late = await rig.client.get(
        "/oauth/authorize",
        params=rig.params(
            client_id=new["client"], redirect_uri=APPS[kind][1], resource=f"{ORIGIN}/a/{slug}/mcp"
        ),
    )
    assert late.status_code == 200
    await slots.close(rig.hub.db, "ayman", slug)
    assert await tool(rig, f"/a/{slug}/mcp", new, "whoami") == (False, 404)
    assert (await refresh(rig, new, new["client"])).status_code == 400
    row = await rig.hub.db.fetchone(
        "SELECT COUNT(*) AS n FROM oauth_requests WHERE status IN ('pending','approved','issued') AND resource LIKE '%/a/%'"
    )
    assert row["n"] == 0
    assert (await tool(rig, "/mcp", a["old"], "whoami", **a["say"]))[1]["id"] == a["id"]
    assert await owner_lines(rig) == []
    # and the same address can be made again; what the first one proved is forgotten
    again = await slots.create_for(rig.hub.db, "ayman", a["id"])
    assert again["slug"] == slug and (await state(rig, slug))["state"] == "made"
    assert await tool(rig, f"/a/{slug}/mcp", new, "whoami") == (False, 401)


async def test_a_code_on_its_way_does_not_open_the_old_way_again(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "claude_app")
    slug, _ = await moved(rig, a)
    await rig.client.get(
        "/oauth/authorize",
        params=rig.params(client_id=CLAUDE, redirect_uri=CLAUDE_CB, resource=f"{ORIGIN}/mcp"),
    )  # approved by itself, not redeemed yet
    await slots.finish_move(rig.hub.db, "ayman", slug)
    row = await rig.hub.db.fetchone("SELECT status FROM oauth_requests ORDER BY rowid DESC LIMIT 1")
    assert row["status"] == "expired"


async def test_a_connector_with_personas_left_behind_it_cannot_be_retired(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    door = {"kind": "chatgpt", "id": a["door"], "say": {}}
    slug, _ = await moved(rig, door)
    with pytest.raises(slots.SlotError, match="alfred, malachi|malachi, alfred"):
        await slots.finish_move(rig.hub.db, "ayman", slug)
    assert (await tool(rig, "/mcp", a["old"], "whoami", persona="alfred"))[0]


async def test_a_persona_never_gets_more_than_its_connector_had(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE agents SET scopes='[\"hub:read\"]' WHERE id=?", (a["door"],))
    slug, new = await moved(rig, a, retire=True)
    ok, me = await tool(rig, f"/a/{slug}/mcp", new, "whoami")
    assert ok and me["scopes"] == ["hub:read"]
    ok, _ = await tool(rig, f"/a/{slug}/mcp", new, "send", to_agent="alfred", text="x")
    assert not ok


async def test_not_every_agent_can_be_moved(auto_rig, monkeypatch):
    rig, a = auto_rig, await shape(auto_rig, "claude_app")
    await local(rig)
    for wrong in ("tenure", "ayman", "nobody"):
        with pytest.raises(slots.SlotError):
            await slots.create_for(rig.hub.db, "ayman", wrong)
    # this switch would retire the plain connector by itself, at the first sign-in
    monkeypatch.setattr(slots, "get_settings", lambda: get_settings().model_copy(update={"oauth_split_shared": True}))  # fmt: skip
    with pytest.raises(slots.SlotError, match="SPLIT_SHARED"):
        await slots.create_for(rig.hub.db, "ayman", a["id"])
    monkeypatch.undo()
    slug, _ = await moved(rig, a, retire=True)
    for step in (slots.finish_move, slots.close):  # there is no old way left to go back to
        with pytest.raises(slots.SlotError, match="only connection"):
            await step(rig.hub.db, "ayman", slug)


# ---------------------------------------------------------------- two at once
async def test_two_presses_at_once_make_one_address_and_retire_once(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    db = rig.hub.db
    got = await at_once(
        db, slots.create_for(db, "ayman", "malachi"), slots.create_for(db, "ayman", "malachi")
    )
    assert sorted(type(x).__name__ for x in got) == ["SlotError", "dict"]
    row = await db.fetchone("SELECT COUNT(*) AS n FROM cloud_slots WHERE agent_id='malachi'")
    assert row["n"] == 1
    new = await sign(rig, "chatgpt", "/a/malachi/mcp", approve=True)
    await tool(rig, "/a/malachi/mcp", new, "whoami", **a["say"])
    # retire against close: one of them wins whole, and the agent is never left without a way in
    got = await at_once(
        db, slots.finish_move(db, "ayman", "malachi"), slots.close(db, "ayman", "malachi")
    )
    assert sum(isinstance(x, slots.SlotError) for x in got) == 1
    ways = [
        (await tool(rig, "/mcp", a["old"], "whoami", **a["say"]))[0],
        (await tool(rig, "/a/malachi/mcp", new, "whoami", **a["say"]))[0],
    ]
    assert sorted(ways) == [False, True]


# ---------------------------------------------------------------- who may do it, and what he sees
async def test_only_the_owner_moves_and_retires(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    await local(rig)
    lead = await agents.create_permanent(
        rig.hub.db, None, id="lead", kind="claude_code", tier="local",
        scopes=["hub:read", "hub:send", "hub:tasks", "hub:rooms", "hub:teams", "hub:provision"],
    )  # fmt: skip
    slug, new = await moved(rig, a)
    steps = ("own", "own/close", "own/retire")
    for token in (lead.token, new["access_token"], a["old"]["access_token"], None):
        cookies = {"hub_session": token} if token else {}
        for step in steps:
            for who in ("malachi", "alfred"):
                r = await rig.private.post(
                    f"/dashboard/agents/{who}/{step}",
                    headers=HX,
                    cookies=cookies,
                    data={"confirm": "yes"},
                )
                assert r.status_code in (401, 403), (step, r.status_code)
        for step in ("close", "finish-move"):
            r = await rig.private.post(
                f"/dashboard/oauth/slots/{slug}/{step}", headers=HX, cookies=cookies
            )
            assert r.status_code in (401, 403)
    assert (await state(rig, slug))["state"] == "works"
    row = await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM cloud_slots")
    assert row["n"] == 1
    listed = await rig.client.post(
        f"/a/{slug}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={"Authorization": f"Bearer {new['access_token']}", **MCP_HDR},
    )
    assert "finish_move" not in listed.text and "cloud_slot" not in listed.text


async def test_the_agents_page_leads_through_the_move(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    base = "/dashboard/agents/malachi"
    page = (await rig.private.get(base + "/drawer")).text
    assert "Give it its own address" in page and 'data-state="shared"' in page
    assert (await rig.private.post(base + "/own")).status_code == 403  # not from another site
    page = (await rig.private.post(base + "/own", headers=HX)).text
    assert f"{ORIGIN}/a/malachi/mcp" in page and "nobody has signed in on it yet" in page
    assert "The old connection keeps working" in page and "Retire" not in page
    assert 'hx-trigger="every 5s"' in page  # it says by itself when something happened
    new = await sign(rig, "chatgpt", "/a/malachi/mcp", approve=True)
    assert "Retire" not in (await rig.private.get(base + "/own")).text
    r = await rig.private.post(base + "/own/retire", headers=HX, data={"confirm": "yes"})
    assert "run out" in r.text  # a press without the question changes nothing
    await tool(rig, "/a/malachi/mcp", new, "whoami", **a["say"])
    page = (await rig.private.get(base + "/own")).text
    assert "New connection works" in page and "Retire the old way in" in page
    panel = (await rig.private.get("/dashboard/fragments/oauth")).text
    assert 'data-state="works"' in panel and "on its old connection and on its new address" in panel
    called = await families.last_calls(rig.hub.db)
    assert "malachi" in called and a["door"] not in called  # shown where it came through
    page = (await rig.private.post(base + "/own/retire", headers=HX)).text
    assert "Yes, retire it" in page and "every 5s" not in page  # the question stays put
    assert (await tool(rig, "/mcp", a["old"], "whoami", **a["say"]))[0]
    ct = page.split('name="ct" value="')[1].split('"')[0]
    page = (await rig.private.post(base + "/own/retire", headers=HX, data={"confirm": "yes", "ct": ct})).text  # fmt: skip
    assert 'data-state="done"' in page and "every 5s" not in page
    assert not (await tool(rig, "/mcp", a["old"], "whoami", **a["say"]))[0]
    assert "malachi" not in {p["id"] for p in await personas.listing(rig.hub.db)}


async def test_a_line_about_a_sign_in_that_ran_out_knows_the_old_way_still_works(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, _ = await moved(rig, a)
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE oauth_refresh SET expires_at='2026-01-01T00:00:00.000Z' WHERE agent_id='malachi'"
        )
    await families.sweep(rig.hub.db)
    assert await owner_lines(rig) == [] and (await state(rig, slug))["state"] == "ended"


# ---------------------------------------------------------------- found by the second pair of eyes
async def test_another_vendors_app_never_signs_in_on_an_address_by_itself(auto_rig):
    """Not only the first time: after that claude.ai, allow-listed too, was let in on ChatGPT's agent without a press. It is said to be
    another app; its own app waits as well, and is not called that."""
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, _ = await moved(rig, a, retire=True)
    r = await rig.client.get(
        "/oauth/authorize",
        params=rig.params(
            client_id=CLAUDE, redirect_uri=CLAUDE_CB, resource=f"{ORIGIN}/a/{slug}/mcp"
        ),
    )
    assert "Waiting for approval" in r.text
    [asked] = await service.pending(rig.hub.db)
    assert asked["wrong_app"]
    with pytest.raises(service.OAuthError):
        await service.auto_approve(rig.hub.db, asked["id"], "claude_app")
    await service.deny(rig.hub.db, "ayman", asked["id"])
    await rig.client.get(
        "/oauth/authorize",
        params=rig.params(
            client_id=CHATGPT, redirect_uri=CHATGPT_CB, resource=f"{ORIGIN}/a/{slug}/mcp"
        ),
    )
    [asked] = await service.pending(rig.hub.db)
    assert not asked["wrong_app"]


async def test_a_persona_does_not_take_its_connectors_deen_along(auto_rig, monkeypatch):
    """Behind the connector the Brain never knew the persona, so the copied scope opened nothing. At its own address it would."""
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    held = ["brain:read:personal/deen", "brain:read:work", "hub:read"]
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET scopes=? WHERE id IN (?, 'malachi')", (json.dumps(held), a["door"])
        )
    slug = (await slots.create_for(rig.hub.db, "ayman", "malachi"))["slug"]
    await rig.client.get(
        "/oauth/authorize",
        params=rig.params(
            client_id=CHATGPT, redirect_uri=CHATGPT_CB, resource=f"{ORIGIN}/a/{slug}/brain/mcp"
        ),
    )
    [asked] = await service.pending(rig.hub.db)
    assert asked["keeps"] == held[1:]
    await service.approve(rig.hub.db, "ayman", asked["id"], ["hub:read"], "chatgpt")
    row = await rig.hub.db.fetchone("SELECT scopes FROM agents WHERE id='malachi'")
    assert json.loads(row["scopes"]) == held[1:]


async def test_what_the_shared_connector_wrote_during_the_move_is_not_marked_as_the_agents_own(auto_rig):  # fmt: skip
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    tenure = await local(rig)
    slug, new = await moved(rig, a)
    await tool(rig, "/mcp", a["old"], "send", to_agent="tenure", text="shared", **a["say"])
    await slots.finish_move(rig.hub.db, "ayman", slug)
    await tool(rig, f"/a/{slug}/mcp", new, "send", to_agent="tenure", text="own")
    got = (await rig.private.get("/v1/inbox?wait=0", headers=tenure)).json()["messages"]
    via = {m["content"]: m["from"]["via"] for m in got}
    assert "shared connector" in via["shared"] and via["own"] == f"chatgpt.com /a/{slug}"


async def test_the_page_never_says_the_old_way_works_when_it_does_not(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, new = await moved(rig, a)
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    url = "/dashboard/agents/malachi/own"
    assert "goes on through the old connection" in (await rig.private.get(url)).text
    await rig.client.post("/oauth/revoke", data={"token": a["old"]["refresh_token"]})
    for page in (url, "/dashboard/fragments/oauth"):
        said = (await rig.private.get(page)).text
        assert "The old connection has no sign-in left" in said and "is then cut off" in said, page
        assert "keeps working" not in said and "goes on through the old" not in said
    # he may still close it, and is told that the agent is now without a way in
    await slots.close(rig.hub.db, "ayman", slug)
    lines = await owner_lines(rig)
    assert "malachi" in lines[-1]


async def test_only_an_answered_call_proves_the_new_address(auto_rig):
    """Neither a tool listing, nor a refresh, nor a call that failed; and a proof made in another agent's address proves nothing here."""
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, new = await moved(rig, a, call=False)
    other, theirs = await moved(rig, a | {"id": "alfred", "say": {"persona": "alfred"}})
    path = f"/a/{slug}/mcp"
    await rig.client.post(
        path,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={"Authorization": f"Bearer {new['access_token']}", **MCP_HDR},
    )
    ok, _ = await tool(rig, path, new, "get_history", room="nowhere", **a["say"])
    assert not ok
    new = (await refresh(rig, new, new["client"])).json()
    assert (await state(rig, slug))["state"] == "signed_in"
    assert (await tool(rig, "/mcp", a["old"], "whoami", **a["say"]))[0]
    assert (await state(rig, slug))["state"] == "signed_in"
    assert (await state(rig, other))["state"] == "works"
    assert (await tool(rig, path, new, "whoami", **a["say"]))[0]
    assert (await state(rig, slug))["state"] == "works"


async def test_a_wrong_chat_that_was_switched_off_is_no_longer_named(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    slug, new = await moved(rig, a)
    await tool(rig, f"/a/{slug}/mcp", new, "whoami", persona="alfred")
    got = await state(rig, slug)
    assert (got["state"], got["other"]) == ("works", "alfred")
    again = await refresh(rig, new, new["client"])
    await tool(rig, f"/a/{slug}/mcp", again.json(), "whoami", **a["say"])
    got = await state(rig, slug)
    assert (got["state"], got["other"]) == ("works", None)


async def test_an_agent_without_any_sign_in_has_nothing_to_move(auto_rig):
    rig = auto_rig
    await agents.create_permanent(
        rig.hub.db, None, id="bare", kind="chatgpt", tier="public", scopes=["hub:read"]
    )
    with pytest.raises(slots.SlotError, match="no connection to move"):
        await slots.create_for(rig.hub.db, "ayman", "bare")


async def test_close_or_revoke_beside_a_sign_in_or_a_call_leaves_nothing_open(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    db = rig.hub.db
    slug, new = await moved(rig, a)
    path = f"/a/{slug}/mcp"
    got = await at_once(
        db,
        slots.close(db, "ayman", slug),
        refresh(rig, new, new["client"]),
        tool(rig, path, new, "whoami", **a["say"]),
    )
    assert got[0] is None
    live = await db.fetchone(
        "SELECT (SELECT COUNT(*) FROM oauth_refresh WHERE agent_id='malachi' AND revoked_at IS NULL) AS r,"
        " (SELECT COUNT(*) FROM tokens WHERE agent_id='malachi' AND revoked_at IS NULL) AS t"
    )
    assert (live["r"], live["t"]) == (0, 0)
    assert (await tool(rig, "/mcp", a["old"], "whoami", **a["say"]))[0]
    # the same address made again: the call that was on its way proves nothing for it
    await slots.create_for(db, "ayman", "malachi")
    await sign(rig, "chatgpt", path, approve=True)
    assert (await state(rig, slug))["state"] == "signed_in"


async def test_retiring_beside_a_revoke_never_revives_the_agent(auto_rig):
    rig, a = auto_rig, await shape(auto_rig, "chatgpt")
    db = rig.hub.db
    slug, new = await moved(rig, a)
    await at_once(
        db,
        slots.finish_move(db, "ayman", slug),
        service.revoke_connection(db, "ayman", "malachi"),
    )
    assert await tool(rig, f"/a/{slug}/mcp", new, "whoami") == (False, 401)
    assert not (await tool(rig, "/mcp", a["old"], "whoami", **a["say"]))[0]


async def test_an_automatic_sign_in_at_an_own_address_does_not_keep_the_widgets_grant(auto_rig):
    rig, db = auto_rig, auto_rig.hub.db
    await sign(
        rig, "claude_app"
    )  # signed in on the shared address, as every connector that can move was
    door = (await db.fetchone("SELECT agent_id FROM oauth_grants WHERE slot=''"))["agent_id"]
    slug = (await slots.create_for(db, "ayman", door))["slug"]
    await sign(rig, "claude_app", f"/a/{slug}/mcp", approve=True)
    await agents.change_scopes(db, "ayman", door, ["hub:owner_view"], grant=True)
    await sign(rig, "claude_app", f"/a/{slug}/mcp", approve=True)  # he presses it: it stays
    row = await db.fetchone("SELECT scopes FROM agents WHERE id=?", (door,))
    assert "hub:owner_view" in row["scopes"]
    async with (
        db.write() as c
    ):  # as an ordinary address, where the same app signs in again by itself
        await c.execute("UPDATE cloud_slots SET owner_approves=0 WHERE slug=?", (slug,))
    r = await rig.client.get(
        "/oauth/authorize",
        params=rig.params(
            client_id=CLAUDE, redirect_uri=CLAUDE_CB, resource=f"{ORIGIN}/a/{slug}/mcp"
        ),
    )
    assert r.status_code == 200
    asked = await db.fetchone(
        "SELECT id, status FROM oauth_requests ORDER BY created_at DESC, id DESC LIMIT 1"
    )
    if asked["status"] == "pending":
        await service.auto_approve(db, asked["id"], "claude_app")
    row = await db.fetchone("SELECT scopes FROM agents WHERE id=?", (door,))
    assert "hub:owner_view" not in row["scopes"] and "hub:read" in row["scopes"]
    told = await db.fetchall(
        "SELECT body FROM messages WHERE json_extract(data,'$.alert')='owner_view_lost'"
    )
    assert len(told) == 1
