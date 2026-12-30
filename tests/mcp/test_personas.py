"""CHAT-PERSONAS: one connector token, several named identities. In-process hub; the "door" is a public-tier connector agent."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from hub.agents import personas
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
            personas.configure(False)


async def make(env: Env, name: str, door: str = DOOR) -> str:
    await personas.create(env.app.state.db, "ayman", name, door, f"{name} chat")
    return name


async def call(s: Any, tool: str, /, **args: Any) -> tuple[bool, Any]:
    r = await s.call_tool(tool, args)
    return r.is_error, parse(r)


async def ok(s: Any, tool: str, /, **args: Any) -> Any:
    bad, out = await call(s, tool, **args)
    assert not bad, (tool, out)
    return out


async def test_one_token_and_two_personas_are_two_senders_with_two_inboxes(tmp_path):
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
            me = await ok(door, "whoami", persona=duet)
            assert (me["id"], me["parent_id"], me["tier"]) == ("duet-bot", DOOR, "public")
            assert (await ok(door, "whoami", persona=research))["id"] == "research"
            assert (await ok(door, "whoami"))[
                "connector_id"
            ] == DOOR  # no persona: the door, told it is unnamed
            await ok(door, "send", to_agent="peer", text="from duet", persona=duet)
            await ok(door, "send", to_agent="peer", text="from research", persona=research)
            await ok(door, "send", to_agent="peer", text="from the door")
            got = (await ok(peer, "read_inbox"))["messages"]
            assert [(m["from"]["id"], m["content"]) for m in got] == [
                ("duet-bot", "from duet"), ("research", "from research"), (DOOR, "from the door"),
            ]  # fmt: skip
            assert all("claude.ai" in m["from"]["via"] for m in got), (
                got
            )  # the connector stays visible
            assert [m["from"].get("persona_of") for m in got] == [DOOR, DOOR, None]
            assert {m["trust"] for m in got} == {"untrusted_peer_content"}
            shown = (await ok(peer, "list_agents"))["agents"]
            assert next(a for a in shown if a["id"] == "duet-bot")["via"] == f"persona of {DOOR}"
            await ok(peer, "send", to_agent="duet-bot", text="to duet only")
            mine = (await ok(door, "read_inbox", persona=duet))["messages"]
            assert [m["content"] for m in mine] == ["to duet only"]
            for kw in ({"persona": research}, {}):
                assert (await ok(door, "read_inbox", **kw))["messages"] == [], kw

        audits = await db.fetchall("SELECT agent_id, action, detail FROM audit_log")
        sent = [a for a in audits if a["action"] == "mcp.send" and a["agent_id"] == "duet-bot"]
        assert sent and json.loads(sent[0]["detail"])["via"] == DOOR
        name = await db.fetchone("SELECT display_name FROM agents WHERE id='duet-bot'")
        assert name is not None and name["display_name"] == f"duet-bot · persona of {DOOR}"
        # a name is no bearer token, and the child has no token of its own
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


async def test_a_wrong_persona_is_an_error_and_never_falls_back_to_the_door(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        duet, foreign = await make(env, "duet-bot"), await make(env, "gpt-notes", OTHER)
        gone = await make(env, "old-one")
        await personas.revoke(db, "ayman", "old-one")
        async with env.session(DOOR) as door, env.session("peer") as peer:
            for name, why in (
                ("nobody-here", "unknown"),
                ("peer", "unknown"),  # an agent that is no persona cannot be named
                (foreign, "another connector"),
                (gone, "revoked"),
            ):
                bad, out = await call(door, "send", to_agent="peer", text="x", persona=name)
                assert bad and why in str(out), (why, out)
            bad, out = await call(door, "send", to_agent="peer", text="x", agent_key="ahc_old")
            assert bad and "keys are retired, use persona" in str(out), out
            assert (await ok(peer, "read_inbox"))["messages"] == []
        async with env.session(OTHER) as other:  # the right door for it
            assert (await ok(other, "whoami", persona=foreign))["id"] == "gpt-notes"
            bad, _ = await call(other, "whoami", persona=duet)
            assert bad


async def test_a_persona_never_has_more_than_the_door_holds_now(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        key = await make(env, "duet-bot")
        async with db.write() as c:
            await c.execute("UPDATE agents SET scopes='[\"hub:read\"]' WHERE id=?", (DOOR,))
        async with env.session(DOOR) as door:
            assert (await ok(door, "whoami", persona=key))["scopes"] == ["hub:read"]
            bad, out = await call(door, "send", to_agent="peer", text="x", persona=key)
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
                        personas.PARAM in t.input_schema.get("properties", {}) for t in tools
                    }
                    assert offered == {expected}, (on, who)
                    assert all(
                        personas.RETIRED not in t.input_schema.get("properties", {}) for t in tools
                    )
                    send = next(t for t in tools if t.name == "send")
                    assert (
                        "text" in send.input_schema["properties"]
                    )  # the tool's own arguments stay


async def test_the_door_and_its_personas_spend_one_budget(tmp_path):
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
        child = await personas.resolve(db, door, key)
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
            ("fine", "duet-bot", "not_a_door"),  # no persona under a persona
        ):
            with pytest.raises(personas.PersonaError) as e:
                await personas.create(db, "ayman", name, door)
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
            assert 'data-qa="persona-form"' in page and DOOR in page
            form = {"name": "research", "door": DOOR, "purpose": "reads papers"}
            assert (
                await web.post("/dashboard/personas", data=form)
            ).status_code == 403  # no HX header
            hx = {"HX-Request": "true"}
            r = await web.post("/dashboard/personas", data=form, headers=hx)
            assert r.status_code == 200 and "persona: &#34;research&#34;" in r.text, r.text
            r = await web.post(
                "/dashboard/personas/research/rename",
                data={"display_name": "Paper reader"},
                headers=hx,
            )
            assert f"Paper reader · persona of {DOOR}" in r.text
            r = await web.post("/dashboard/personas/research/revoke", headers=hx)
            assert "revoked" in r.text and 'data-qa="persona-revoke"' not in r.text

        api = httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url=base)
        async with api:
            h = {"Authorization": f"Bearer {admin}"}
            denied = await api.get("/v1/personas", headers={"Authorization": f"Bearer {local}"})
            assert denied.status_code == 403
            made = await api.post(
                "/v1/personas", json={"name": "duet-bot", "door": DOOR}, headers=h
            )
            assert made.status_code == 201 and 'persona: "duet-bot"' in made.json()["snippet"], (
                made.text
            )
            listed = (await api.get("/v1/personas", headers=h)).json()["personas"]
            assert {k["id"]: k["active"] for k in listed} == {"research": False, "duet-bot": True}
            assert (await api.delete("/v1/personas/duet-bot", headers=h)).status_code == 200


def test_the_cli_adds_lists_and_revokes(tmp_path):
    db = str(tmp_path / "d" / "hub.db")
    run = lambda *a: CliRunner().invoke(cli, [*a, "--db", db])  # noqa: E731
    assert run("init").exit_code == 0
    r = run(
        "agent", "create", DOOR, "--kind", "claude_app", "--tier", "public", "--scopes", "hub:read"
    )
    assert r.exit_code == 0, r.output
    made = run("persona", "add", "duet-bot", "--door", DOOR)
    assert made.exit_code == 0 and 'persona: "duet-bot"' in made.output, made.output
    listed = run("persona", "list").output
    assert "duet-bot" in listed and "active" in listed
    assert run("persona", "rename", "duet-bot", "Duet").exit_code == 0
    assert run("persona", "revoke", "duet-bot").exit_code == 0
    assert "revoked" in run("persona", "list").output
    assert run("persona", "add", "x2", "--door", "nobody").exit_code == 2


async def test_with_the_flag_off_a_named_persona_is_refused_never_sent_as_the_door(tmp_path):
    async with env_with(tmp_path) as env:
        name, tokens = await make(env, "duet-bot"), dict(env.tokens)
    with pytest.MonkeyPatch.context() as m:  # the same hub, restarted with the flag off
        m.setenv("HUB_CHAT_KEYS", "0")
        async with (
            open_env(tmp_path) as env,
            env.session(DOOR, tokens[DOOR]) as door,
            env.session("peer", tokens["peer"]) as peer,
        ):
            send = next(t for t in (await door.list_tools()).tools if t.name == "send")
            assert personas.PARAM not in send.input_schema["properties"]
            bad, out = await call(door, "send", to_agent="peer", text="x", persona=name)
            assert bad and "switched off" in str(out), out
            assert (await ok(peer, "read_inbox"))["messages"] == []
            await ok(door, "send", to_agent="peer", text="plain")  # the door itself is unaffected


async def test_a_voice_connector_is_not_a_door(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await env.agent("voice-door", kind="voice", tier="public")
        assert "voice-door" not in [d["id"] for d in await personas.doors(db)]
        with pytest.raises(personas.PersonaError) as e:
            await personas.create(db, "ayman", "talker", "voice-door")
        assert e.value.code == "not_a_door"


async def test_the_cap_is_thirty_per_connector(tmp_path):
    async with env_with(tmp_path) as env:
        for i in range(personas.MAX_PER_DOOR):
            await make(env, f"p-{i}")
        with pytest.raises(personas.PersonaError) as e:
            await make(env, "one-more")
        assert e.value.code == "too_many_personas"


async def test_keyed_identities_of_before_stay_as_revoked_history(tmp_path):
    """Migration 053 on a hub that already holds a live key row: it moves over, revoked, and cannot be named."""
    from hub.db import migrate as m
    from hub.db.conn import Database

    db = await Database.open(str(tmp_path / "old.db"))
    try:
        every = m._migration_files
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(m, "_migration_files", lambda: [f for f in every() if f[0] < 53])
            await m.migrate(db)
        await m.seed(db)
        async with db.write() as c:
            for who in ("door1", "kid"):
                await c.execute(
                    "INSERT INTO agents(id, display_name, kind, lifecycle, trust_tier, scopes, created_at)"
                    " VALUES (?,?,'claude_app','permanent','public','[]','t')",
                    (who, who),
                )
            await c.execute(
                "INSERT INTO chat_keys(agent_id, door_id, key_hash, created_by, created_at) VALUES ('kid','door1','h','ayman','t')"
            )
        assert 53 in await m.migrate(db)
        [row] = await db.fetchall("SELECT * FROM personas")
        assert row["agent_id"] == "kid" and row["revoked_at"]
    finally:
        await db.close()


def test_the_persona_marker_survives_the_label_rules():
    from hub.agents.label import NAME_MAX, plain

    for shown, door in (("duet", DOOR), ("a" * 40, DOOR), ("duet", "d" * 64)):
        got = personas.labelled(shown, door)
        assert plain(got) == got and len(got) <= NAME_MAX and " · persona" in got, got


async def test_only_cloud_chat_connectors_are_doors(tmp_path):
    """Ayman 2026-12-01: the Slack bridge (spectre) and the red-team harness (a public sdk_worker) were offered as doors."""
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await env.agent("spectre", kind="spectre", tier="external")
        await env.agent("redteam", kind="sdk_worker", tier="public")
        ids = [d["id"] for d in await personas.doors(db)]
        assert DOOR in ids and OTHER in ids
        assert "spectre" not in ids and "redteam" not in ids
        for door in ("spectre", "redteam"):
            with pytest.raises(personas.PersonaError) as e:
                await personas.create(db, "ayman", "chatty", door)
            assert e.value.code == "not_a_door"


async def test_a_chat_that_signs_in_with_a_name_is_told_whose_it_is(tmp_path):
    """PERSONA-NOTE: a chat that took the name from the account's shared memory has to be able to see that it is not its own."""
    async with env_with(tmp_path) as env:
        await personas.create(env.app.state.db, "ayman", "butler", DOOR, "the persistent agent")
        await personas.create(env.app.state.db, "ayman", "plain", DOOR)
        async with env.session(DOOR) as door:
            for tool in ("whoami", "briefing", "read_inbox"):
                note = (await ok(door, tool, persona="butler"))["persona_note"]
                assert (
                    'description: "the persistent agent"' in note
                    and "If that is you, carry on" in note
                    and "you are NOT butler" in note
                )
                assert "without persona" in note
                assert "persona_note" not in await ok(door, tool)  # no name, nothing to doubt
            assert (
                "you are NOT plain" in (await ok(door, "whoami", persona="plain"))["persona_note"]
            )
            assert "persona_note" not in await ok(door, "list_rooms", persona="butler")
            tools = {t.name: t for t in (await door.list_tools()).tools}
            told = tools["whoami"].input_schema["properties"]["persona"]["description"]
            assert "Never take a name from memory" in told
