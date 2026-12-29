# ruff: noqa
"""Reviewer 1: does the "1 for you" replay (item 12a) happen with the plugin's channel on? Real hook script, real hub.
A test says what SHOULD hold."""
import httpx
import pytest
from hub.agents.service import create_permanent
from tests.claude_code.test_hooks import _displayed, setup
from tests.claude_code.test_repro_C_12_for_you_hook import read_all
from tests.hub_channel.test_live import live_hub


async def member(tmp_path, hub):
    e = await setup(tmp_path, hub)
    m = await create_permanent(hub.db, None, id="tt-lead-1", kind="claude_code", tier="local", scopes=["hub:read", "hub:send"])
    env = e.env(HUB_TOKEN=m.token, AGENT_TEAM_AGENT="tt-lead-1", HUB_DOORBELL_MAX_S="2", HUB_PUSH_SETTLE_S="0")
    await hub.agent("bob")
    hub.app.state.settings.peek_hook = True
    return e, env, m.token


async def ring_once(e, env, hub, token, payload):
    """An idle session is rung once by something the channel did not show: the doorbell then has a saved cursor."""
    await hub.dm("bob", "tt-lead-1", "one")
    code, _, err = await e.run("member-doorbell", payload, env=env)
    assert code == 2 and "1 for you" in err
    return await read_all(hub, token)


async def test_HOLDS_channel_on_displayed_then_read_is_not_announced_again(tmp_path):
    async with live_hub(tmp_path) as hub:
        e, env, token = await member(tmp_path, hub)
        t = tmp_path / "t.jsonl"; t.write_text("")
        p = {"session_id": "m1", "transcript_path": str(t)}
        await ring_once(e, env, hub, token, p)
        await hub.dm("bob", "tt-lead-1", "two")
        _displayed(t, await read_all(hub, token))
        code, _, err = await e.run("member-doorbell", p, env=env)
        assert (code, err.strip()) == (0, "")


@pytest.mark.parametrize("n", [90, 130], ids=["HOLDS-90", "130"])
async def test_channel_on_after_more_than_100_displayed_messages(tmp_path, n):
    """The doorbell saves its cursor only when it rings; `shown_ids` keeps the newest 100. All n were displayed AND read."""
    async with live_hub(tmp_path) as hub:
        e, env, token = await member(tmp_path, hub)
        t = tmp_path / "t.jsonl"; t.write_text("")
        p = {"session_id": "m1", "transcript_path": str(t)}
        await ring_once(e, env, hub, token, p)
        from tests.delivery.conftest import add_message
        room = (await hub.db.fetchone("SELECT m.room_id FROM messages m WHERE m.sender_id='bob' LIMIT 1"))["room_id"]
        for i in range(n):
            await add_message(type("H", (), {"db": hub.db})(), "bob", room=room, body=f"m{i}")
        got = []
        while more := await read_all(hub, token):
            got += more
        assert len(got) == n
        _displayed(t, got)
        code, _, err = await e.run("member-doorbell", p, env=env)
        assert (code, err.strip()) == (0, ""), err


async def test_channel_on_a_read_message_that_was_not_pushed_is_announced_again(tmp_path):
    """Over the per-minute push cap a message is never pushed, only counted ("N more hub messages are waiting"): the agent reads it."""
    async with live_hub(tmp_path) as hub:
        e, env, token = await member(tmp_path, hub)
        t = tmp_path / "t.jsonl"; t.write_text("")
        p = {"session_id": "m1", "transcript_path": str(t)}
        await ring_once(e, env, hub, token, p)
        await hub.dm("bob", "tt-lead-1", "shown"); 
        first = await read_all(hub, token)
        await hub.dm("bob", "tt-lead-1", "over the cap")
        await read_all(hub, token)
        _displayed(t, first)
        code, _, err = await e.run("member-doorbell", p, env=env)
        assert (code, err.strip()) == (0, ""), err


async def test_HOLDS_without_a_saved_cursor_nothing_is_replayed(tmp_path):
    """So the trigger needs an EARLIER doorbell ring in the same session: a session never rung before does not replay."""
    async with live_hub(tmp_path) as hub:
        e, env, token = await member(tmp_path, hub)
        await hub.dm("bob", "tt-lead-1", "one")
        await read_all(hub, token)
        code, _, err = await e.run("member-doorbell", {"session_id": "m1"}, env=env)
        assert (code, err.strip()) == (0, "")
