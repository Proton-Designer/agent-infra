"""Item 31: a running session hears of a tool the hub has gained, without a restart of the session."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from hub_channel.config import Settings
from hub_channel.link import HubLink
from hub_channel.server import ChannelServer
from tests.hub_channel.test_unit import FakeLink

NEW = {"name": "team_add_member", "description": "d", "inputSchema": {"type": "object"}}


class Link(FakeLink):
    next_connect = HubLink.next_connect  # the real waiting, over this link's count of connections

    def __init__(self) -> None:
        super().__init__()
        self.connects, self._again, self.asked = 1, asyncio.Event(), 0

    async def list_tools(self, wait_s: float = 5.0):
        self.asked += 1
        return await super().list_tools(wait_s)

    def restarted(self) -> None:
        self.connects += 1
        self._again.set()


async def until(true: Callable[[], bool]) -> None:
    for _ in range(400):
        if true():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("it did not happen")


async def session(look_s: float = 60.0) -> tuple[ChannelServer, Link, list[dict[str, Any]]]:
    link, out = Link(), []

    async def write(msg: dict[str, Any]) -> None:
        out.append(msg)

    server = ChannelServer(link, Settings(), write)  # type: ignore[arg-type]
    server.tools_look_s = look_s
    await server._tools_list()  # noqa: SLF001  what the session is given when it starts
    return server, link, out


def changed(out: list[dict[str, Any]]) -> int:
    return sum(m.get("method") == "notifications/tools/list_changed" for m in out)


async def test_after_a_restart_of_the_hub_only_a_different_list_is_announced_and_once():
    server, link, out = await session()
    await asyncio.sleep(0)  # the watch stands ready
    link.restarted()
    await until(lambda: link.asked == 2)
    assert changed(out) == 0  # the same tools: nothing said

    link.tools = [*(link.tools or []), NEW]
    link.restarted()
    await until(lambda: changed(out) == 1)
    link.restarted()  # the session has not asked again yet: not said twice
    await until(lambda: link.asked == 4)
    assert changed(out) == 1

    got = await server._tools_list()  # noqa: SLF001
    assert "team_add_member" in [t["name"] for t in got["tools"]]
    link.restarted()
    await until(lambda: link.asked == 6)
    assert changed(out) == 1
    server._tools_watch.cancel()  # type: ignore[union-attr]  # noqa: SLF001


async def test_a_restart_that_breaks_no_connection_is_seen_at_the_next_look():
    server, link, out = await session(look_s=0.01)
    link.tools = [*(link.tools or []), NEW]
    await until(lambda: changed(out) == 1)
    asked = link.asked
    await until(lambda: link.asked >= asked + 3)
    assert changed(out) == 1 and link.connects == 1
    server._tools_watch.cancel()  # type: ignore[union-attr]  # noqa: SLF001


async def test_a_look_that_fails_some_other_way_does_not_end_the_watch():
    server, link, out = await session(look_s=0.01)
    real, broke = link.list_tools, []

    async def once(wait_s: float = 5.0):
        if not broke:
            broke.append(True)
            raise RuntimeError("x")
        return await real(wait_s)

    link.list_tools = once  # type: ignore[method-assign]
    link.tools = [*(link.tools or []), NEW]
    await until(lambda: changed(out) == 1)
    assert broke
    server._tools_watch.cancel()  # type: ignore[union-attr]  # noqa: SLF001
