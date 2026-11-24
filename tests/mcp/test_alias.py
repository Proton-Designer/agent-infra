"""TASK-121: agent aliases (DM, mentions, whois/verify_agent, list_agents, REST, collision refusal, CLI) and the durable Brain /
contact defaults (the code version of last night's prod DB edits)."""

import json

import httpx2
import pytest
from typer.testing import CliRunner

from hub.agents import alias, brain_defaults
from hub.agents import service as agents
from hub.auth import scopes as sc
from hub.cli import app as cli_app
from hub.config import Settings
from tests.mcp.conftest import Env, parse, with_env


async def rest(env: Env, token: str, method: str, path: str, **kw):
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=env.app), base_url="http://127.0.0.1:8700"
    ) as c:
        return await c.request(method, path, headers={"authorization": f"Bearer {token}"}, **kw)


@with_env
async def test_an_alias_reaches_the_agent_in_dm_mentions_whois_verify_and_list(env: Env):
    db = env.app.state.db
    await env.agent("alice")
    await env.agent("oauth-claude-ai-cb7f", "claude_app", "public")
    await alias.set_alias(db, "cli", "duet", "oauth-claude-ai-cb7f")
    async with env.session("alice") as a:
        # whois / verify_agent by alias answer for the real agent
        card = parse(await a.call_tool("whois", {"agent_id": "duet"}))["passport"]
        assert card["agent_id"] == "oauth-claude-ai-cb7f"
        number = card["verification"]
        ok = parse(
            await a.call_tool("verify_agent", {"agent_id": "duet", "verification_number": number})
        )
        assert ok["valid"] is True and ok["agent_id"] == "oauth-claude-ai-cb7f"
        # list_agents shows the alias on the agent
        rows = parse(await a.call_tool("list_agents", {}))["agents"]
        by_id = {r["id"]: r for r in rows}
        assert (
            by_id["oauth-claude-ai-cb7f"]["aliases"] == ["duet"] and "aliases" not in by_id["alice"]
        )
        # a DM to the alias lands in the REAL agent's DM room; the sender is still the token's identity
        sent = parse(
            await a.call_tool(
                "send",
                {
                    "to_agent": "duet",
                    "text": "hello duet",
                    "mentions": ["duet", "oauth-claude-ai-cb7f"],
                },
            )
        )
        assert sent["id"] and sent["seq"]
    row = await db.fetchone(
        "SELECT sender_id, mentions FROM messages WHERE room_id=?",
        ("dm:alice:oauth-claude-ai-cb7f",),
    )
    assert row["sender_id"] == "alice"
    assert json.loads(row["mentions"]) == ["oauth-claude-ai-cb7f"]  # alias and id are ONE mention
    assert (
        await db.fetchone("SELECT 1 FROM rooms WHERE id='dm:alice:duet'") is None
    )  # no room named after the alias
    async with env.session("oauth-claude-ai-cb7f") as c:
        m = parse(await c.call_tool("read_inbox", {}))["messages"][0]
        assert m["from"]["id"] == "alice" and "duet" not in str(m["from"])


@with_env
async def test_rest_lookups_resolve_the_alias_too(env: Env):
    db = env.app.state.db
    tok = await env.agent("alice")
    await env.agent("bob")
    await alias.set_alias(db, "cli", "robert", "bob")
    assert (await rest(env, tok, "GET", "/v1/agents/robert")).json()["id"] == "bob"
    assert (await rest(env, tok, "GET", "/v1/agents/robert/passport")).json()["agent_id"] == "bob"
    r = await rest(env, tok, "POST", "/v1/dm/robert/messages", json={"body": "hi"})
    assert r.status_code == 201 and r.json()["room_id"] == "dm:alice:bob"
    assert (await rest(env, tok, "GET", "/v1/agents/nobody-here")).status_code == 404


@with_env
async def test_aliases_share_the_agent_id_namespace(env: Env):
    db = env.app.state.db
    await env.agent("alice")
    await env.agent("bob")
    with pytest.raises(alias.AliasError) as e:  # an alias cannot equal a real agent id
        await alias.set_alias(db, "cli", "alice", "bob")
    assert e.value.status == 409
    await alias.set_alias(db, "cli", "bobby", "bob")
    with pytest.raises(agents.AgentError) as e2:  # and an agent id cannot equal an alias
        await agents.create_permanent(
            db, None, id="bobby", kind="claude_code", tier="local", scopes=["hub:read"]
        )
    assert e2.value.status == 409
    with pytest.raises(alias.AliasError) as e3:  # one alias, one target
        await alias.set_alias(db, "cli", "bobby", "alice")
    assert e3.value.status == 409
    assert (await alias.set_alias(db, "cli", "bobby", "bob"))["created"] is False  # idempotent
    for bad in ("Bad Alias", "", "x" * 65, "-lead"):
        with pytest.raises(alias.AliasError):
            await alias.set_alias(db, "cli", bad, "bob")
    for protected in ("ayman", "system"):  # never a lookalike of the owner / the hub
        with pytest.raises(alias.AliasError):
            await alias.set_alias(db, "cli", "me", protected)
        with pytest.raises(alias.AliasError):
            await alias.set_alias(db, "cli", protected, "bob")
    with pytest.raises(alias.AliasError):  # unknown target
        await alias.set_alias(db, "cli", "ghost", "no-such-agent")
    out = await alias.remove_alias(db, "cli", "bobby")
    assert out["agent_id"] == "bob" and await alias.resolve(db, "bobby") == "bobby"
    with pytest.raises(alias.AliasError):
        await alias.remove_alias(db, "cli", "bobby")
    audited = [
        r["action"]
        for r in await db.fetchall("SELECT action FROM audit_log WHERE action LIKE 'agent.%alias'")
    ]
    assert audited == ["agent.alias", "agent.unalias"]


def test_the_cli_sets_and_removes_an_alias(tmp_path):
    import sqlite3

    path = str(tmp_path / "hub.db")
    runner = CliRunner()
    assert (
        runner.invoke(
            cli_app, ["agent", "create", "bob", "--kind", "claude_code", "--db", path]
        ).exit_code
        == 0
    )

    def aliases() -> list[tuple[str, str]]:
        c = sqlite3.connect(path)
        try:
            return c.execute("SELECT alias, agent_id FROM agent_aliases").fetchall()
        finally:
            c.close()

    r = runner.invoke(cli_app, ["agent", "alias", "robert", "bob", "--db", path])
    assert r.exit_code == 0 and "robert -> bob" in r.output, r.output
    assert aliases() == [("robert", "bob")]
    clash = runner.invoke(cli_app, ["agent", "alias", "bob", "bob", "--db", path])
    assert clash.exit_code == 1 and aliases() == [("robert", "bob")]
    assert (
        runner.invoke(
            cli_app, ["agent", "alias", "robert", "bob", "--remove", "--db", path]
        ).exit_code
        == 2
    )
    assert (
        runner.invoke(cli_app, ["agent", "alias", "robert", "--db", path]).exit_code == 2
    )  # neither an id nor --remove
    r = runner.invoke(cli_app, ["agent", "alias", "robert", "--remove", "--db", path])
    assert r.exit_code == 0 and "removed: robert -> bob" in r.output and aliases() == []


# ---------------------------------------------------------------- durable defaults
def settings(**kw) -> Settings:
    return Settings(db_path=":memory:", **kw)


def test_brain_targets_give_every_domain_and_personal_deen_only_to_the_allow_list():
    st = settings(brain_deen_agents=["oauth-claude-ai-cb7f", "spectre"])
    base = ["brain:read", "hub:read", "hub:send"]
    other = brain_defaults.target(base, "oauth-chatgpt-1234", st)
    assert "brain:read_content" in other and "brain:read" in other and "hub:read" in other
    assert "brain:read:business" in other and "brain:read:research" in other
    assert "brain:read:network" in other and "brain:read:personal" in other  # TASK-163
    assert "brain:read:people" not in other and "brain:read:deen" not in other
    assert "brain:read:personal/deen" not in other
    ok = brain_defaults.target(base, "spectre", st)
    assert "brain:read:personal/deen" in ok and len(ok) == len(other) + 1
    # deen is also STRIPPED from an agent that is not allow-listed (sub-domains too, old and new path), content-scoped or not
    dirty = [
        *base,
        "brain:read:deen",
        "brain:read:deen/notes",
        "brain:read_content:deen",
        "brain:read:personal/deen",
    ]
    assert not any("deen" in s for s in brain_defaults.target(dirty, "someone", st))
    # the old top-level scopes of an allow-listed agent MOVE to the new path (no duplicate deen scope left behind)
    moved = brain_defaults.target([*base, "brain:read:deen"], "spectre", st)
    assert "brain:read:personal/deen" in moved and "brain:read:deen" not in moved
    # people -> network
    legacy = brain_defaults.target(
        [*base, "brain:read:people", "brain:read_content:people"], "x", st
    )
    assert "brain:read:people" not in legacy and "brain:read_content:people" not in legacy
    assert "brain:read:network" in legacy and "brain:read_content:network" in legacy
    # a sub-folder of the old People domain collapses to a VALID two-segment scope (L1)
    sub = brain_defaults.target([*base, "brain:read:people/friends"], "x", st)
    assert "brain:read:network/people" in sub and not any(x.count("/") > 1 for x in sub)
    assert all(sc.split_domain_scope(x) for x in sub if x.startswith("brain:read:"))
    assert brain_defaults.target(other, "oauth-chatgpt-1234", st) == other  # idempotent
    assert brain_defaults.target(ok, "spectre", st) == ok
    assert all(s in sc.ALL_SCOPES or sc.split_domain_scope(s) for s in other)
    # nobody is allow-listed by default
    assert "brain:read:personal/deen" not in brain_defaults.target(base, "spectre", settings())


@with_env
async def test_sync_brain_scopes_brings_public_agents_in_line_and_reports_the_diff(
    env: Env,
):
    st = settings(brain_deen_agents=["spectre"])
    db = env.app.state.db
    await env.agent("spectre", "spectre", "public")
    await env.agent("oauth-gemini-aaaa", "gemini", "public")
    await env.agent("localbot")  # local tier: untouched
    await env.agent(
        "redteam", "sdk_worker", "public"
    )  # a TEST agent: never widened by sync (TASK-127)
    await env.agent(
        "val-g", "gemini", "public"
    )  # public + a connector kind, but NOT owner-approved (no OAuth grant)
    async with db.write() as c:  # as if created before the defaults
        await c.execute("UPDATE agents SET contact_policy='contacts_only'")
        await c.execute(  # the owner-approved connector: it has an OAuth grant
            "INSERT INTO oauth_grants(client_id, agent_id, client_name, redirect_uris, doc_hash, created_at)"
            " VALUES ('https://g.example/c.json', 'oauth-gemini-aaaa', 'G', '[]', 'h', '2026-01-01T00:00:00.000Z')"
        )
        await c.execute(
            "UPDATE agents SET scopes=? WHERE id='oauth-gemini-aaaa'",
            (json.dumps(["brain:read", "brain:read:deen", "brain:read:people", "hub:read"]),),
        )
        await c.execute(  # spectre still holds the OLD top-level deen scope: it must MOVE to personal/deen
            "UPDATE agents SET scopes=? WHERE id='spectre'",
            (json.dumps(["brain:read", "brain:read:deen", "hub:read"]),),
        )
    dry = await brain_defaults.sync(db, "cli", st, contacts=True, dry_run=True)
    assert {d["agent"] for d in dry} == {"spectre", "oauth-gemini-aaaa"}  # not redteam, not val-g
    row = await db.fetchone(
        "SELECT scopes, contact_policy FROM agents WHERE id='oauth-gemini-aaaa'"
    )
    assert (
        "brain:read:deen" in row["scopes"] and row["contact_policy"] == "contacts_only"
    )  # dry run changed nothing
    diff = {d["agent"]: d for d in await brain_defaults.sync(db, "cli", st, contacts=True)}
    assert diff["oauth-gemini-aaaa"]["removed"] == ["brain:read:deen", "brain:read:people"]
    assert "brain:read:network" in diff["oauth-gemini-aaaa"]["added"]
    assert diff["spectre"]["removed"] == ["brain:read:deen"]  # the old scope goes ...
    assert "brain:read:personal/deen" in diff["spectre"]["added"]  # ... the new one comes
    assert (
        "brain:read_content" in diff["oauth-gemini-aaaa"]["added"]
        and diff["spectre"]["contact"] == "contacts_only -> open"
    )
    spectre = await db.fetchone("SELECT scopes, contact_policy FROM agents WHERE id='spectre'")
    assert (
        "brain:read:personal/deen" in json.loads(spectre["scopes"])
        and "brain:read:deen" not in json.loads(spectre["scopes"])
        and spectre["contact_policy"] == "open"
    )
    gem = json.loads(
        (await db.fetchone("SELECT scopes FROM agents WHERE id='oauth-gemini-aaaa'"))["scopes"]
    )
    assert not any("deen" in x or x == "brain:read:people" for x in gem)
    assert "brain:read:business" in gem and "brain:read:network" in gem
    assert json.loads(
        (await db.fetchone("SELECT scopes FROM agents WHERE id='localbot'"))["scopes"]
    ) == sorted(sc.TIER_MAX_SCOPES["local"] - {"agents:spawn"})
    assert (
        await brain_defaults.sync(db, "cli", st, contacts=True) == []
    )  # idempotent: already in line
    assert await db.fetchone("SELECT 1 FROM audit_log WHERE action='agent.sync_brain_scopes'")


@with_env
async def test_open_contact_kinds_default_and_an_explicit_policy_wins(env: Env):
    db = env.app.state.db
    await env.agent("conn-claude", "claude_app", "public")
    await env.agent("spectre", "spectre", "public")
    await env.agent("pub-worker", "sdk_worker", "public")  # not an open kind
    await agents.create_permanent(
        db,
        None,
        id="conn-closed",
        kind="chatgpt",
        tier="public",
        scopes=["hub:read"],
        contact_policy="contacts_only",
    )
    pol = {
        r["id"]: r["contact_policy"]
        for r in await db.fetchall("SELECT id, contact_policy FROM agents")
    }
    assert pol["conn-claude"] == "open" and pol["spectre"] == "open"
    assert pol["pub-worker"] == "contacts_only" and pol["conn-closed"] == "contacts_only"
