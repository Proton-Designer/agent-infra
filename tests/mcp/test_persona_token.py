"""PERSONA-TOKEN: a persona speaks only through its connector's token. No path gives it a token of its own, a token it already had
stops working, and the console and verify_agent say what it is."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from hub.agents import service as agents
from hub.agents.passport import verify
from hub.agents.service import create_permanent
from hub.auth import scopes as sc
from hub.auth.tokens import PersonaToken, issue_token
from tests.mcp.test_personas import DOOR, env_with, make

SQL = (
    Path(__file__).resolve().parents[2] / "hub" / "db" / "migrations" / "063_persona_no_token.sql"
).read_text()

HX = {"HX-Request": "true"}


async def owner(env) -> str:
    return (
        await create_permanent(
            env.app.state.db,
            None,
            id="ayman",
            kind="human",
            tier="owner",
            scopes=sorted(sc.ALL_SCOPES),
            allow_owner=True,
        )
    ).token


def web(env):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app, client=("127.0.0.1", 5)),
        base_url="http://127.0.0.1:8700",
    )


async def test_no_path_gives_a_persona_a_token_and_normal_agents_rotate_as_before(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await make(env, "research")
        admin = await owner(env)
        with pytest.raises(agents.AgentError) as e:
            await agents.rotate_token(db, "ayman", "research")
        assert e.value.code == "persona_no_token" and "connector" in e.value.message
        with pytest.raises(agents.AgentError):
            await agents.issue_extra_token(db, "ayman", "research", 60)
        async with (
            db.write() as c
        ):  # the one place every token is made refuses too (CLI, OAuth, anything new)
            with pytest.raises(PersonaToken):
                await issue_token(c, "research", None)
        async with web(env) as w:
            h = {"Authorization": f"Bearer {admin}"}
            r = await w.post("/v1/agents/research/token/rotate", headers=h)
            assert r.status_code == 409 and "persona" in r.text, r.text  # the admin API
            ok = await w.post(
                f"/v1/agents/{DOOR}/token/rotate", headers=h
            )  # the door itself rotates as before
            assert ok.status_code == 200 and ok.json()["token"], ok.text
        assert (await agents.rotate_token(db, "ayman", "peer")).token  # a normal agent too
        assert not await db.fetchall(
            "SELECT 1 FROM tokens WHERE agent_id='research' AND revoked_at IS NULL"
        )  # none live


async def test_a_token_a_persona_already_had_is_refused_everywhere(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await make(env, "research")
        async with db.write() as c:  # what an owner "rotate token" made before the rule
            _, token = await _raw_token(c, "research")
        async with web(env) as w:
            r = await w.get("/v1/inbox", headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 401, r.text
        row = await db.fetchone(
            "SELECT detail FROM audit_log WHERE action LIKE 'auth.deny%' AND agent_id='research'"
        )
        assert row is not None and "persona_token" in row["detail"]  # and the denial is audited


async def _raw_token(c, agent_id):
    """A token row as the old code made it (issue_token refuses now)."""
    from hub.auth.tokens import generate_token, hash_token
    from hub.db.util import new_id, now

    tok = generate_token()
    await c.execute(
        "INSERT INTO tokens(id, agent_id, hash, created_at) VALUES (?,?,?,?)",
        (new_id(), agent_id, hash_token(tok), now()),
    )
    return "x", tok


async def test_the_migration_revokes_and_audits_the_tokens_personas_already_hold(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await make(env, "research")
        async with db.write() as c:
            await _raw_token(c, "research")
        sql = SQL
        async with db.write() as c:
            await c.executescript(sql)
        assert not await db.fetchall(
            "SELECT 1 FROM tokens WHERE agent_id='research' AND revoked_at IS NULL"
        )
        got = await db.fetchall("SELECT action, target FROM audit_log WHERE id LIKE 'mig063-%'")
        assert [(r["action"], r["target"]) for r in got] == [("token.revoke", "research")]
        async with db.write() as c:  # a second run changes nothing
            await c.executescript(sql)
        assert len(await db.fetchall("SELECT 1 FROM audit_log WHERE id LIKE 'mig063-%'")) == 1


async def test_the_console_hides_rotate_for_a_persona_and_verify_agent_says_persona(tmp_path):
    async with env_with(tmp_path) as env:
        db = env.app.state.db
        await make(env, "research")
        admin = await owner(env)
        async with web(env) as w:
            assert (await w.post("/dashboard/login", data={"token": admin})).status_code == 303
            persona = (await w.get("/dashboard/agents/research/drawer", headers=HX)).text
            assert 'data-qa="agent-rotate"' not in persona and "no token of its own" in persona
            normal = (await w.get("/dashboard/agents/peer/drawer", headers=HX)).text
            assert 'data-qa="agent-rotate"' in normal
        got = await verify(db, "research", "x")
        assert got["persona_of"] == DOOR
        assert "persona_of" not in await verify(db, "peer", "x")
