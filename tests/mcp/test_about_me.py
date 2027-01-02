"""Item 32: what an agent is told about itself at its first call (whoami, briefing, its passport)."""

from __future__ import annotations

import httpx2

from hub.agents import profile
from hub.db.util import now
from tests.mcp.conftest import Env, parse, with_env
from tests.mcp.test_personas import DOOR, env_with, make, ok


async def add_team(db, agent_id: str, purpose: str | None = "Looks after the hub") -> None:
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, color, purpose, kind, host, policies, status, created_by, created_at, updated_at)"
            " VALUES ('hubbers','Hub Team','blue',?,'claude_code','mini','{}','running','ayman',?,?)",
            (purpose, ts, ts),
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, role_key, model, position, added_at)"
            " VALUES ('hubbers',?,'Engineer 1','engineer','sonnet',0,?)",
            (agent_id, ts),
        )


async def add_order(db, gid: str, agent: str | None, team: str | None = None, status="active"):
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO goals(id, title, status, created_at, updated_at, created_by, definition_of_done)"
            " VALUES (?,?,?,?,?,'ayman','done')",
            (gid, f"order {gid}", status, ts, ts),
        )
        await c.execute(
            "INSERT INTO goal_assignees(goal_id, agent_id, team_id) VALUES (?,?,?)",
            (gid, agent, team),
        )


@with_env
async def test_an_agent_learns_its_name_and_is_asked_for_a_purpose_until_it_has_one(env: Env):
    await env.agent("alice")
    async with env.session("alice") as a:
        for tool in ("whoami", "briefing"):
            me = parse(await a.call_tool(tool, {}))["about_me"]
            assert "alice" in me["name"] and me["to_do"] == profile.HINT
            assert "purpose" not in me and "orders" not in me
        await a.call_tool("register_self", {"purpose": "reviews diffs"})
        me = parse(await a.call_tool("whoami", {}))["about_me"]
        assert (me["purpose"], me["purpose_from"]) == ("reviews diffs", "written for you")
        assert "to_do" not in me


@with_env
async def test_a_team_member_gets_its_purpose_from_its_role_and_its_own_words_win(env: Env):
    await env.agent("alice")
    await env.agent("bob")
    db = env.app.state.db
    await add_team(db, "alice")
    want = "Engineer 1 of the team Hub Team. The team: Looks after the hub"
    async with env.session("alice") as a, env.session("bob") as b:
        me = parse(await a.call_tool("whoami", {}))["about_me"]
        assert (me["purpose"], me["purpose_from"]) == (want, "your team role")
        card = parse(await b.call_tool("whois", {"agent_id": "alice"}))["passport"]
        assert card["purpose"] == want and card["purpose_source"] == "team"
        assert card["purpose_declared"] is False
        await a.call_tool("register_self", {"purpose": "fixes parsers"})
        card = parse(await b.call_tool("whois", {"agent_id": "alice"}))["passport"]
        assert card["purpose"] == "fixes parsers" and card["purpose_source"] == "declared"


@with_env
async def test_an_outside_connector_reads_no_team_and_no_typed_purpose(env: Env):
    await env.agent("alice")
    await env.agent("carol")
    await env.agent("cloud", kind="chatgpt", tier="public")
    db = env.app.state.db
    await add_team(db, "alice", "PRIVATE-TEAM-PURPOSE")
    async with db.write() as c:
        await c.execute(
            """UPDATE agents SET agent_card='{"purpose": "PRIVATE-TYPED"}' WHERE id='carol'"""
        )
    async with env.session("cloud") as s:
        for who in ("alice", "carol"):
            out = parse(await s.call_tool("whois", {"agent_id": who}))
            assert "PRIVATE" not in str(out) and out["passport"]["purpose_source"] == "template"
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=env.app), base_url="http://127.0.0.1:8700"
    ) as c:
        for who, token, sees in (
            ("alice", "cloud", False),
            ("alice", "carol", True),
            ("carol", "cloud", False),
            ("carol", "alice", True),
        ):
            r = await c.get(
                f"/v1/agents/{who}/passport",
                headers={"authorization": f"Bearer {env.tokens[token]}"},
            )
            assert r.status_code == 200 and ("PRIVATE" in r.text) is sees, (who, token, r.text)


@with_env
async def test_the_purpose_typed_at_registration_is_not_lost(env: Env):
    await env.agent("alice")
    db = env.app.state.db
    async with db.write() as c:
        await c.execute(
            """UPDATE agents SET agent_card='{"purpose": "answers the phone"}' WHERE id='alice'"""
        )
    await add_team(db, "alice")
    async with env.session("alice") as a:
        me = parse(await a.call_tool("whoami", {}))["about_me"]
        assert (me["purpose"], me["purpose_from"]) == ("answers the phone", "written for you")
        card = parse(await a.call_tool("whois", {"agent_id": "alice"}))["passport"]
        assert card["purpose"] == "answers the phone" and card["purpose_source"] == "registration"


@with_env
async def test_a_long_or_missing_team_purpose_stays_one_short_line(env: Env):
    await env.agent("alice")
    db = env.app.state.db
    await add_team(db, "alice", "first line\nsecond " + "x" * 400)
    got = await profile.team_purpose(db, "alice")
    assert got and "\n" not in got and len(got) <= profile.PURPOSE_MAX and got.endswith("…")
    async with db.write() as c:
        await c.execute("UPDATE teams SET purpose=NULL")
    assert await profile.team_purpose(db, "alice") == "Engineer 1 of the team Hub Team."
    async with db.write() as c:
        await c.execute("UPDATE teams SET status='archived'")
    assert await profile.team_purpose(db, "alice") is None


@with_env
async def test_orders_are_its_own_and_its_teams_active_ones_only(env: Env):
    await env.agent("alice")
    await env.agent("bob")
    db = env.app.state.db
    await add_team(db, "alice")
    await add_order(db, "mine", "alice")
    await add_order(db, "teams", None, "hubbers")
    await add_order(db, "bobs", "bob")
    await add_order(db, "finished", "alice", status="done")
    async with env.session("alice") as a:
        me = parse(await a.call_tool("briefing", {}))["about_me"]
        assert sorted(o["id"] for o in me["orders"]) == ["mine", "teams"]
        assert me["orders"][0]["from"] == "ayman"


async def test_a_named_chat_is_told_about_itself_and_the_shared_connector_is_not(tmp_path):
    async with env_with(tmp_path) as env:
        duet = await make(env, "duet-bot")
        await add_order(env.app.state.db, "for-duet", duet)
        async with env.session(DOOR) as door:
            me = (await ok(door, "whoami", persona=duet))["about_me"]
            assert me["purpose"] == "duet-bot chat" and me["orders"][0]["id"] == "for-duet"
            assert (await ok(door, "briefing", persona=duet))["about_me"] == me
            for tool in ("whoami", "briefing"):
                assert "about_me" not in await ok(door, tool)


@with_env
async def test_lists_and_whois_say_the_word_and_what_each_one_is_for(env: Env):
    await env.agent("alice")
    await env.agent("member")
    await env.agent("node-mini", kind="sdk_worker")
    await env.agent("chat", kind="claude_app", tier="public")
    await env.agent("cloud", kind="chatgpt", tier="public")
    db = env.app.state.db
    await add_team(db, "member")
    async with db.write() as c:
        await c.execute("UPDATE teams SET status='stopped'")
        await c.execute(  # a live session: its plugin's heartbeat
            "INSERT INTO presence(agent_id, status, heartbeat_at) VALUES ('alice','idle',?)"
            " ON CONFLICT(agent_id) DO UPDATE SET status='idle', heartbeat_at=excluded.heartbeat_at",
            (now(),),
        )
        await c.execute("""UPDATE agents SET wake='{"type":"tmux"}' WHERE id='member'""")
    async with env.session("alice") as a:
        rows = {x["id"]: x for x in parse(await a.call_tool("list_agents", {}))["agents"]}
        assert rows["alice"]["reach"] == "rings"
        assert rows["member"]["reach"] == "gone" and "is stopped" in rows["member"]["reach_note"]
        assert "reachability" not in rows["member"]  # it said "reachable (doorbell)"
        assert rows["chat"]["reach"] == "reads when opened"
        assert rows["chat"]["reachability"].startswith("on demand")  # the older words stay
        assert "reach" not in rows["node-mini"]  # a service reads nothing
        assert rows["node-mini"]["purpose"].startswith("Service: hub-node on mini")
        assert rows["member"]["purpose"].startswith("Engineer 1 of the team Hub Team")
        card = parse(await a.call_tool("whois", {"agent_id": "member"}))["passport"]
        assert card["reach"] == "gone" and "is stopped" in card["reach_note"]
        assert card["reachability"] is None
        card = parse(await a.call_tool("whois", {"agent_id": "node-mini"}))["passport"]
        assert card["purpose_source"] == "service" and "reach" not in card
    async with env.session("cloud") as s:  # an outside caller: the word, no team name
        rows = parse(await s.call_tool("list_agents", {}))["agents"]
        assert {x["id"]: x.get("reach") for x in rows}["member"] == "gone"
        assert not any("reach_note" in x or "purpose" in x for x in rows)
        card = parse(await s.call_tool("whois", {"agent_id": "member"}))["passport"]
        assert card["reach"] == "gone" and "reach_note" not in card
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=env.app), base_url="http://127.0.0.1:8700"
    ) as c:
        auth = {"authorization": f"Bearer {env.tokens['cloud']}"}
        r = await c.get("/v1/agents/member", headers=auth)
        assert r.json()["presence"]["reach"] == "gone" and "stopped" not in r.text, r.text
