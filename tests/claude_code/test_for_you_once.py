"""The false "1 for you": the plugin's real doorbell against a real hub. What the agent has read is never announced again, with the
plugin's channel on or off."""

import httpx
import pytest

from hub.agents.service import create_permanent
from tests.claude_code.test_hooks import _displayed, setup
from tests.delivery.conftest import add_message
from tests.hub_channel.test_live import live_hub

ME = "tt-lead-1"


class Session:
    """One idle Claude Code session that an earlier doorbell has already rung once: that ring saved its cursor."""

    def __init__(self, tmp_path, hub):
        self.tmp, self.hub = tmp_path, hub
        self.log = tmp_path / "t.jsonl"
        self.log.write_text("")
        self.payload = {"session_id": "m1", "transcript_path": str(self.log)}

    async def start(self):
        self.e = await setup(self.tmp, self.hub)
        made = await create_permanent(
            self.hub.db, None, id=ME, kind="claude_code", tier="local", scopes=["hub:read", "hub:send"]
        )  # fmt: skip
        self.token = made.token
        self.env = self.e.env(
            HUB_TOKEN=made.token, AGENT_TEAM_AGENT=ME, HUB_DOORBELL_MAX_S="2", HUB_PUSH_SETTLE_S="0"
        )
        await self.hub.agent("bob")
        self.hub.app.state.settings.peek_hook = True
        await self.hub.dm("bob", ME, "one")
        assert await self.doorbell() == (2, "hub: 1 for you - call read_inbox")
        await self.read_all()
        return self

    async def doorbell(self):
        code, _, err = await self.e.run("member-doorbell", self.payload, env=self.env)
        return code, err.strip().split("\n")[0]

    async def read_all(self):
        got = []
        head = {"authorization": f"Bearer {self.token}"}
        async with httpx.AsyncClient(base_url=self.hub.url, headers=head) as c:
            while page := (await c.get("/v1/inbox", params={"limit": 100})).json()["messages"]:
                await c.post("/v1/inbox/read", json={"up_to_seq": page[-1]["seq"]})
                got += page
        return got


async def test_a_message_read_in_the_turn_is_not_announced_when_the_turn_ends(tmp_path):
    async with live_hub(tmp_path) as hub:
        s = await Session(tmp_path, hub).start()
        await hub.dm("bob", ME, "two")
        assert len(await s.read_all()) == 1
        assert await s.doorbell() == (0, "")
        await hub.dm("bob", ME, "three")
        assert (await s.doorbell())[0] == 2  # a new one still rings


@pytest.mark.parametrize("n", [90, 130])
async def test_with_the_channel_on_after_many_displayed_messages(tmp_path, n):
    """The doorbell remembers the newest 100 it saw displayed; every one of the n was displayed and read."""
    async with live_hub(tmp_path) as hub:
        s = await Session(tmp_path, hub).start()
        room = (await hub.db.fetchone("SELECT room_id FROM messages WHERE sender_id='bob'"))[0]
        for i in range(n):
            await add_message(hub, "bob", room=room, body=f"m{i}")  # type: ignore[arg-type]
        got = await s.read_all()
        assert len(got) == n
        _displayed(s.log, got)
        assert await s.doorbell() == (0, "")


async def test_with_the_channel_on_a_message_over_its_push_cap(tmp_path):
    """Only counted for the session, never pushed: it read it itself."""
    async with live_hub(tmp_path) as hub:
        s = await Session(tmp_path, hub).start()
        await hub.dm("bob", ME, "shown")
        _displayed(s.log, await s.read_all())
        await hub.dm("bob", ME, "over the cap")
        await s.read_all()
        assert await s.doorbell() == (0, "")
