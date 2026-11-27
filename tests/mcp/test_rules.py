from hub.rules import service as rules
from tests.mcp.conftest import Env, parse, with_env


@with_env
async def test_whoami_and_briefing_carry_the_agents_rules(env: Env):
    await env.agent("alice")
    async with env.session("alice") as s:
        me = parse(await s.call_tool("whoami", {}))
        brief = parse(await s.call_tool("briefing", {}))
    mine = await rules.resolve_agent(env.app.state.db, "alice")
    for out in (me, brief):
        assert out["rules_hash"] == mine["hash"] and out["rules_text"] == mine["text"]
    assert "task card" in me["rules_text"] and me["id"] == "alice"
    row = await env.app.state.db.fetchone(
        "SELECT loaded_hash FROM rule_agent_state WHERE agent_id='alice'"
    )
    assert row["loaded_hash"] == mine["hash"]
