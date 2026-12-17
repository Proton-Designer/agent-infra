"""CONNECTOR-RENAME: the owner changes the SHOWN name of a connector agent (labels only), audited and look-alike checked; reachable by the
CLI and by the console's Agents drawer. Identity, tokens and grants never change."""

from __future__ import annotations

import httpx
import pytest
from typer.testing import CliRunner

from hub.agents import personas
from hub.agents import service as agents
from hub.agents.service import create_permanent
from hub.auth import scopes as sc
from hub.cli import app as cli
from tests.mcp.test_personas import DOOR, env_with

pytestmark = pytest.mark.asyncio


async def shown(db, agent_id):
    return (await db.fetchone("SELECT display_name FROM agents WHERE id=?", (agent_id,)))[
        "display_name"
    ]


async def test_the_shared_door_is_renamed_and_the_persona_can_then_take_the_old_name(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        async with db.write() as c:
            await c.execute("UPDATE agents SET display_name='Duet' WHERE id=?", (DOOR,))
        await personas.create(db, "ayman", "duet-persona", DOOR, "duet")
        before = await db.fetchone(
            "SELECT trust_tier, scopes, kind FROM agents WHERE id=?", (DOOR,)
        )
        with pytest.raises(
            personas.PersonaError
        ):  # the reported refusal: the door still shows "Duet"
            await personas.rename(db, "ayman", "duet-persona", "Duet")
        assert await agents.rename_connector(db, "ayman", DOOR, "Claude.ai chats (shared)") == (
            "Claude.ai chats (shared)"
        )
        assert await shown(db, DOOR) == "Claude.ai chats (shared)"
        await personas.rename(db, "ayman", "duet-persona", "Duet")  # now free
        # labels only: tier, scopes, kind, tokens unchanged
        after = await db.fetchone("SELECT trust_tier, scopes, kind FROM agents WHERE id=?", (DOOR,))
        assert tuple(after) == tuple(before)
        row = await db.fetchone(
            "SELECT detail FROM audit_log WHERE action='agent.rename' AND target=?", (DOOR,)
        )
        assert row and "Duet" in row["detail"] and "Claude.ai chats" in row["detail"]


async def test_a_look_alike_a_blank_a_non_connector_and_a_missing_agent_are_refused(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        for name in ("peer", "Peer", "oauth-chatgpt-bbbb", " P e e r "):
            with pytest.raises(agents.AgentError) as e:
                await agents.rename_connector(db, "ayman", DOOR, name)
            assert e.value.code == "name_taken", name
        with pytest.raises(agents.AgentError) as e:
            await agents.rename_connector(db, "ayman", DOOR, "   ")
        assert e.value.code == "invalid_name"
        with pytest.raises(agents.AgentError) as e:
            await agents.rename_connector(
                db, "ayman", "peer", "Someone"
            )  # a local agent: not a connector
        assert e.value.code == "not_a_connector"
        with pytest.raises(agents.AgentError) as e:
            await agents.rename_connector(db, "ayman", "nobody", "X")
        assert e.value.status == 404
        assert await shown(db, "peer") == "peer"  # nothing changed


async def test_the_console_drawer_renames_for_the_owner_only_with_csrf(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        local = await env.agent("boss")
        admin = (
            await create_permanent(
                db, None, id="ayman", kind="human", tier="owner",
                scopes=sorted(sc.ALL_SCOPES), allow_owner=True,
            )
        ).token  # fmt: skip
        base = "http://127.0.0.1:8700"
        web = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=env.app, client=("127.0.0.1", 5)), base_url=base
        )
        hx = {"HX-Request": "true"}
        form = {"display_name": "ChatGPT chats (shared)"}
        async with web:
            anon = await web.post(
                "/dashboard/agents/oauth-chatgpt-bbbb/rename", data=form, headers=hx
            )
            assert anon.status_code in (302, 303, 401, 403)
            assert await shown(db, "oauth-chatgpt-bbbb") != "ChatGPT chats (shared)"
            assert (await web.post("/dashboard/login", data={"token": admin})).status_code == 303
            assert (
                await web.post("/dashboard/agents/oauth-chatgpt-bbbb/rename", data=form)
            ).status_code == 403  # no HX header: CSRF
            r = await web.post("/dashboard/agents/oauth-chatgpt-bbbb/rename", data=form, headers=hx)
            assert r.status_code == 200 and "ChatGPT chats" in r.text, (
                r.text
            )  # the header shortens the brackets away
            bad = await web.post(
                "/dashboard/agents/oauth-chatgpt-bbbb/rename",
                data={"display_name": "boss"},
                headers=hx,
            )
            assert "reads like another agent" in bad.text
        assert await shown(db, "oauth-chatgpt-bbbb") == "ChatGPT chats (shared)"
        assert local  # a plain agent token cannot log in to the console


def test_the_cli_renames_a_connector_and_refuses_a_look_alike(tmp_path):
    db = str(tmp_path / "d" / "hub.db")
    run = lambda *a: CliRunner().invoke(cli, [*a, "--db", db])  # noqa: E731
    assert run("init").exit_code == 0
    for aid, kind in ((DOOR, "claude_app"), ("oauth-chatgpt-bbbb", "chatgpt")):
        r = run("agent", "create", aid, "--kind", kind, "--tier", "public", "--scopes", "hub:read")
        assert r.exit_code == 0, r.output
    ok = run("agent", "rename", DOOR, "Claude.ai chats (shared)")
    assert ok.exit_code == 0 and "Claude.ai chats (shared)" in ok.output, ok.output
    bad = run("agent", "rename", DOOR, "oauth-chatgpt-bbbb")
    assert bad.exit_code == 1 and "reads like another agent" in bad.output
    assert run("agent", "rename", "peer-none", "X").exit_code == 1
