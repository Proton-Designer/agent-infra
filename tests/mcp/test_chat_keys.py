"""CHAT-KEYS: one connector token, several identities. In-process hub; the "door" is a public-tier connector agent."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from hub.agents import chat_keys
from hub.agents.service import create_permanent
from hub.auth import scopes as sc
from hub.cli import app as cli
from hub.public.app import _no_key
from tests.mcp.conftest import Env, open_env, parse

DOOR, OTHER = "oauth-claude-ai-aaaa", "oauth-chatgpt-bbbb"


@contextlib.asynccontextmanager
async def env_with(tmp_path, on: bool = True) -> AsyncIterator[Env]:
    with pytest.MonkeyPatch.context() as m:
        m.setenv("HUB_CHAT_KEYS", "1" if on else "0")
        try:
            async with open_env(tmp_path) as env:
                await env.agent(DOOR, kind="claude_app", tier="public")
                await env.agent(OTHER, kind="chatgpt", tier="public")
                await env.agent("peer")
                yield env
        finally:
            chat_keys.configure(False)


async def make(env: Env, name: str, door: str = DOOR) -> str:
    return (await chat_keys.create(env.app.state.db, "ayman", name, door, f"{name} chat"))["key"]


async def call(s: Any, tool: str, /, **args: Any) -> tuple[bool, Any]:
    r = await s.call_tool(tool, args)
    return r.is_error, parse(r)


async def ok(s: Any, tool: str, /, **args: Any) -> Any:
    bad, out = await call(s, tool, **args)
    assert not bad, (tool, out)
    return out


async def test_one_token_and_two_keys_are_two_senders_with_two_inboxes(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        async with db.write() as c:  # the door signed in over OAuth
            await c.execute(
                "INSERT INTO oauth_grants(client_id, slot, agent_id, client_name, created_at)"
                " VALUES ('https://claude.ai/oauth/x', '', ?, 'Claude', 't')",
                (DOOR,),
            )
        duet, research = await make(env, "duet-bot"), await make(env, "research")
        async with env.session(DOOR) as door, env.session("peer") as peer:
            me = await ok(door, "whoami", agent_key=duet)
            assert (me["id"], me["parent_id"], me["tier"]) == ("duet-bot", DOOR, "public")
            assert (await ok(door, "whoami", agent_key=research))["id"] == "research"
            assert (await ok(door, "whoami"))["id"] == DOOR  # no key: the door, as before
            await ok(door, "send", to_agent="peer", text="from duet", agent_key=duet)
            await ok(door, "send", to_agent="peer", text="from research", agent_key=research)
            await ok(door, "send", to_agent="peer", text="from the door")
            got = (await ok(peer, "read_inbox"))["messages"]
            assert [(m["from"]["id"], m["content"]) for m in got] == [
                ("duet-bot", "from duet"), ("research", "from research"), (DOOR, "from the door"),
            ]  # fmt: skip
            assert all("claude.ai" in m["from"]["via"] for m in got), (
                got
            )  # the connector stays visible
            await ok(peer, "send", to_agent="duet-bot", text="to duet only")
            mine = (await ok(door, "read_inbox", agent_key=duet))["messages"]
            assert [m["content"] for m in mine] == ["to duet only"]
            for kw in ({"agent_key": research}, {}):
                assert (await ok(door, "read_inbox", **kw))["messages"] == [], kw

        audits = await db.fetchall("SELECT agent_id, action, detail FROM audit_log")
        sent = [a for a in audits if a["action"] == "mcp.send" and a["agent_id"] == "duet-bot"]
        assert sent and json.loads(sent[0]["detail"])["via"] == DOOR
        everything = json.dumps([dict(a) for a in audits])
        assert duet not in everything and research not in everything
        # the key is no bearer token, and the child has no token of its own
        assert (
            await db.fetchone(
                "SELECT 1 FROM tokens WHERE agent_id='duet-bot' AND revoked_at IS NULL"
            )
            is None
        )
        async with env.session("peer") as peer:  # seen: its presence is fresh
            assert (await ok(peer, "whois", agent_id="duet-bot"))["passport"]["last_seen"]
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env.app), base_url="http://127.0.0.1:8700"
        )
        async with http:
            r = await http.get("/v1/inbox", headers={"Authorization": f"Bearer {duet}"})
        assert r.status_code == 401


async def test_a_wrong_key_is_an_error_and_never_falls_back_to_the_door(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        duet, foreign = await make(env, "duet-bot"), await make(env, "gpt-notes", OTHER)
        gone = await make(env, "old-one")
        await chat_keys.revoke(db, "ayman", "old-one")
        async with env.session(DOOR) as door, env.session("peer") as peer:
            for key, why in (
                ("ahc_nope", "unknown"),
                (foreign, "another connector"),
                (gone, "revoked"),
            ):
                bad, out = await call(door, "send", to_agent="peer", text="x", agent_key=key)
                assert bad and why in str(out), (why, out)
            assert (await ok(peer, "read_inbox"))["messages"] == []
        async with env.session(OTHER) as other:  # the right door for it
            assert (await ok(other, "whoami", agent_key=foreign))["id"] == "gpt-notes"
            bad, _ = await call(other, "whoami", agent_key=duet)
            assert bad


async def test_a_key_never_gives_more_than_the_door_holds_now(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        key = await make(env, "duet-bot")
        async with db.write() as c:
            await c.execute("UPDATE agents SET scopes='[\"hub:read\"]' WHERE id=?", (DOOR,))
        async with env.session(DOOR) as door:
            assert (await ok(door, "whoami", agent_key=key))["scopes"] == ["hub:read"]
            bad, out = await call(door, "send", to_agent="peer", text="x", agent_key=key)
            assert bad and "hub:send" in str(out), out


async def test_only_connectors_are_offered_the_argument_and_only_with_the_flag(tmp_path):
    for on in (True, False):
        folder = tmp_path / str(on)
        folder.mkdir()
        async with env_with(folder, on) as env:
            for who, expected in ((DOOR, on), ("peer", False)):
                async with env.session(who) as s:
                    tools = (await s.list_tools()).tools
                    offered = {
                        chat_keys.PARAM in t.input_schema.get("properties", {}) for t in tools
                    }
                    assert offered == {expected}, (on, who)
                    send = next(t for t in tools if t.name == "send")
                    assert (
                        "text" in send.input_schema["properties"]
                    )  # the tool's own arguments stay


async def test_the_door_and_its_keys_spend_one_budget(tmp_path):
    from hub.limits.manager import _budget

    async with env_with(tmp_path) as env:
        db = env.app.state.db
        key = await make(env, "duet-bot")
        row = await db.fetchone("SELECT scopes FROM agents WHERE id=?", (DOOR,))
        from hub.auth.deps import AuthContext

        door = AuthContext(
            agent_id=DOOR, kind="claude_app", tier="public", lifecycle="permanent", parent_id=None,
            scopes=frozenset(json.loads(row["scopes"])), token_id="t",
        )  # fmt: skip
        child = await chat_keys.resolve(db, door, key)
        assert _budget(child) == _budget(door) == DOOR


async def test_names_are_checked_and_only_connectors_can_be_doors(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await make(env, "duet-bot")
        for name, door, code in (
            ("duet-bot", DOOR, "name_taken"),
            ("peer", DOOR, "name_taken"),
            ("Bad Name", DOOR, "invalid_name"),
            ("fine", "peer", "not_a_door"),
            ("fine", "duet-bot", "not_a_door"),  # a key cannot be hung under a keyed agent
        ):
            with pytest.raises(chat_keys.ChatKeyError) as e:
                await chat_keys.create(db, "ayman", name, door)
            assert e.value.code == code, (name, door, e.value.code)


def test_the_trace_log_never_carries_a_key():
    got = _no_key(
        {
            "name": "send",
            "arguments": {"text": "hi", "agent_key": "ahc_secret", "list": [{"agent_key": "x"}]},
        }
    )
    assert "ahc_secret" not in json.dumps(got) and got["arguments"]["text"] == "hi"


async def test_the_owner_manages_keys_in_the_console_and_the_admin_api(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        local = await env.agent("boss")
        admin = (
            await create_permanent(
                db,
                None,
                id="ayman",
                kind="human",
                tier="owner",
                scopes=sorted(sc.ALL_SCOPES),
                allow_owner=True,
            )
        ).token
        base = "http://127.0.0.1:8700"
        web = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env.app, client=("127.0.0.1", 5)), base_url=base
        )
        async with web:
            assert (await web.post("/dashboard/login", data={"token": admin})).status_code == 303
            page = (await web.get("/dashboard/agents")).text
            assert 'data-qa="chat-key-form"' in page and DOOR in page
            form = {"name": "research", "door": DOOR, "purpose": "reads papers"}
            assert (
                await web.post("/dashboard/chat-keys", data=form)
            ).status_code == 403  # no HX header
            hx = {"HX-Request": "true"}
            r = await web.post("/dashboard/chat-keys", data=form, headers=hx)
            assert (
                r.status_code == 200
                and "agent_key" in r.text
                and r.headers["cache-control"] == "no-store"
            )
            key = r.text.split("agent_key: &#34;")[1].split("&#34;")[0]
            assert key.startswith(chat_keys.PREFIX)
            assert key not in (await web.get("/dashboard/agents")).text  # shown once
            r = await web.post(
                "/dashboard/chat-keys/research/rename",
                data={"display_name": "Paper reader"},
                headers=hx,
            )
            assert "Paper reader" in r.text
            r = await web.post("/dashboard/chat-keys/research/revoke", headers=hx)
            assert "revoked" in r.text and 'data-qa="chat-key-revoke"' not in r.text

        api = httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url=base)
        async with api:
            h = {"Authorization": f"Bearer {admin}"}
            denied = await api.get("/v1/chat-keys", headers={"Authorization": f"Bearer {local}"})
            assert denied.status_code == 403
            made = await api.post(
                "/v1/chat-keys", json={"name": "duet-bot", "door": DOOR}, headers=h
            )
            assert made.status_code == 201 and made.json()["key"] in made.json()["snippet"], (
                made.text
            )
            listed = (await api.get("/v1/chat-keys", headers=h)).json()["keys"]
            assert {k["id"]: k["active"] for k in listed} == {"research": False, "duet-bot": True}
            assert "key_hash" not in json.dumps(listed) and made.json()["key"] not in json.dumps(
                listed
            )
            assert (await api.delete("/v1/chat-keys/duet-bot", headers=h)).status_code == 200


def test_the_cli_adds_lists_and_revokes(tmp_path):
    db = str(tmp_path / "d" / "hub.db")
    run = lambda *a: CliRunner().invoke(cli, [*a, "--db", db])  # noqa: E731
    assert run("init").exit_code == 0
    r = run(
        "agent", "create", DOOR, "--kind", "claude_app", "--tier", "public", "--scopes", "hub:read"
    )
    assert r.exit_code == 0, r.output
    made = run("chat-key", "add", "duet-bot", "--door", DOOR)
    assert made.exit_code == 0 and f'agent_key: "{chat_keys.PREFIX}' in made.output, made.output
    listed = run("chat-key", "list").output
    assert "duet-bot" in listed and "active" in listed and chat_keys.PREFIX not in listed
    assert run("chat-key", "revoke", "duet-bot").exit_code == 0
    assert "revoked" in run("chat-key", "list").output
    assert run("chat-key", "add", "x2", "--door", "nobody").exit_code == 2


async def test_with_the_flag_off_again_a_passed_key_is_refused_never_sent_as_the_door(tmp_path):
    async with env_with(tmp_path) as env:
        key, tokens = await make(env, "duet-bot"), dict(env.tokens)
    with pytest.MonkeyPatch.context() as m:  # the same hub, restarted with the flag off
        m.setenv("HUB_CHAT_KEYS", "0")
        async with (
            open_env(tmp_path) as env,
            env.session(DOOR, tokens[DOOR]) as door,
            env.session("peer", tokens["peer"]) as peer,
        ):
            send = next(t for t in (await door.list_tools()).tools if t.name == "send")
            assert chat_keys.PARAM not in send.input_schema["properties"]
            bad, out = await call(door, "send", to_agent="peer", text="x", agent_key=key)
            assert bad and "switched off" in str(out), out
            assert (await ok(peer, "read_inbox"))["messages"] == []
            await ok(door, "send", to_agent="peer", text="no key")  # the door itself is unaffected


async def test_a_voice_connector_is_not_a_door(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await env.agent("voice-door", kind="voice", tier="public")
        assert "voice-door" not in [d["id"] for d in await chat_keys.doors(db)]
        with pytest.raises(chat_keys.ChatKeyError) as e:
            await chat_keys.create(db, "ayman", "talker", "voice-door")
        assert e.value.code == "not_a_door"
