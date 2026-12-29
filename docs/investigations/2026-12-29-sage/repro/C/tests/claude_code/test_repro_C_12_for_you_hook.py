# ruff: noqa
"""Item 12, the hook side: the plugin's real script against a real hub. Each test says what SHOULD hold."""
import json
import httpx
from hub.agents.service import create_permanent
from hub.delivery.inbox import peek_counts
from tests.claude_code.test_hooks import setup
from tests.delivery.conftest import add_message
from tests.hub_channel.test_live import live_hub


async def member(tmp_path, hub):
    e = await setup(tmp_path, hub)
    m = await create_permanent(hub.db, None, id="tt-lead-1", kind="claude_code", tier="local", scopes=["hub:read", "hub:send"])
    env = e.env(HUB_TOKEN=m.token, AGENT_TEAM_AGENT="tt-lead-1", HUB_DOORBELL_MAX_S="2", HUB_PUSH_SETTLE_S="0")
    await hub.agent("bob")
    hub.app.state.settings.peek_hook = True
    return e, env, m.token


async def read_all(hub, token, only_mentions=False):
    async with httpx.AsyncClient(base_url=hub.url, headers={"authorization": f"Bearer {token}"}) as c:
        got = (await c.get("/v1/inbox", params={"mentions_only": str(only_mentions).lower(), "limit": 100})).json()["messages"]
        if got:
            await c.post("/v1/inbox/read", json={"up_to_seq": got[-1]["seq"]})
        return got


async def test_a_message_read_in_the_turn_is_not_announced_again_when_the_turn_ends(tmp_path):
    async with live_hub(tmp_path) as hub:
        e, env, token = await member(tmp_path, hub)
        stop = {"session_id": "m1"}
        await hub.dm("bob", "tt-lead-1", "one")          # rings an idle lead: the doorbell writes its cursor
        code, _, err = await e.run("member-doorbell", stop, env=env)
        assert code == 2 and "1 for you" in err
        assert len(await read_all(hub, token)) == 1
        # next turn: a DM arrives, the prompt hook says it, the lead READS it, then the turn ends
        await hub.dm("bob", "tt-lead-1", "two")
        code, out, _ = await e.run("member-prompt", {**stop, "prompt": "go"}, env=env)
        assert "hub: 1 for you" in out
        assert len(await read_all(hub, token)) == 1
        # meanwhile a fixed line lands in #ops, which needs no reply
        await add_message(type("H", (), {"db": hub.db})(), "system", room="room-ops", kind="system", body="A machine is reporting again.")
        peek = await peek_counts(hub.db, "tt-lead-1")
        assert (await e.run("member-stop", stop, env=env))[1] == ""      # the Stop hook agrees: nothing
        code, _, err = await e.run("member-doorbell", stop, env=env)
        left = [(m["room"], m["content"]) for m in await read_all(hub, token)]
        assert (code, err.strip()) == (0, ""), f"doorbell says {err.strip()!r}; peek says for_me={peek['for_me']}; what read_inbox then returns: {left}"


async def test_control_the_same_without_reading_does_ring(tmp_path):
    async with live_hub(tmp_path) as hub:
        e, env, token = await member(tmp_path, hub)
        await hub.dm("bob", "tt-lead-1", "one")
        code, _, err = await e.run("member-doorbell", {"session_id": "m1"}, env=env)
        assert code == 2 and "1 for you" in err
