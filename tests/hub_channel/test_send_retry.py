"""TASK-228: hub_channel gives each send an id and keeps it until the hub answers, so a retry after a drop is one message."""

from __future__ import annotations

from hub_channel.config import Settings
from hub_channel.link import HubUnavailable
from hub_channel.server import ChannelServer


class Link:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.drop = 0

    async def list_tools(self, wait_s: float = 5.0):
        return [{"name": "send", "inputSchema": {"properties": {"text": {}, "client_msg_id": {}}}}]

    async def call_tool(self, name, args):
        self.calls.append(args)
        if self.drop:
            self.drop -= 1
            raise HubUnavailable("connection reset")
        return {"content": [{"type": "text", "text": "ok"}]}


async def test_a_resent_message_keeps_its_id_until_it_is_answered():
    link = Link()
    server = ChannelServer(link, Settings(), None)  # type: ignore[arg-type]
    await server._tools_list()
    link.drop = 1
    args = {"to_agent": "bob", "text": "once"}
    lost = await server._tools_call({"name": "send", "arguments": args})
    assert lost["isError"]
    await server._tools_call({"name": "send", "arguments": args})  # the agent tries again
    await server._tools_call(
        {"name": "send", "arguments": args}
    )  # a deliberate second message, after an answer
    ids = [c["client_msg_id"] for c in link.calls]
    assert ids[0] == ids[1] and ids[2] != ids[1] and "client_msg_id" not in args
    await server._tools_call({"name": "send", "arguments": {**args, "client_msg_id": "mine"}})
    assert link.calls[-1]["client_msg_id"] == "mine"
    other = ChannelServer(link, Settings(), None)  # type: ignore[arg-type]
    await other._tools_call(
        {"name": "send", "arguments": args}
    )  # a hub whose send takes no id gets none
    assert "client_msg_id" not in link.calls[-1]
