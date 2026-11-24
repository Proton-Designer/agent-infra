"""TASK-177: a compact push header says "reply in this room" with the DM's room id (dm:a:b): send(room=<that id>) must work."""

from tests.mcp.conftest import Env, parse, with_env


@with_env
async def test_send_accepts_a_dm_room_id_for_a_reply(env: Env):
    await env.agent("alice")
    await env.agent("bob")
    async with env.session("alice") as a, env.session("bob") as b:
        await a.call_tool("send", {"to_agent": "bob", "text": "ping"})
        got = parse(await b.call_tool("read_inbox", {}))["messages"][0]
        assert got["room"] == "dm:alice:bob"
        sent = await b.call_tool(
            "send", {"room": got["room"], "text": "pong", "reply_to": got["id"]}
        )
        assert not sent.is_error, sent
        back = parse(await a.call_tool("read_inbox", {"room": "dm:alice:bob"}))["messages"]
        assert [m["content"] for m in back] == ["pong"] and back[0]["thread_root"] == got["id"]
