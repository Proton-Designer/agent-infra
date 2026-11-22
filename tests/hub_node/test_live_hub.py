"""hub_node against the REAL hub app (uvicorn on a free port): auth, presence, heartbeat, reconnect."""

import asyncio

from hub_node.client import HubNode
from tests.delivery.conftest import live  # noqa: F401  (re-export fixture)
from tests.hub_node.test_client import FakeRunner, settings


async def wait_for(cond, wait_s=5.0):
    end = asyncio.get_running_loop().time() + wait_s
    while not await cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


async def test_the_node_authenticates_and_shows_up_as_the_machines_presence(live, tmp_path):  # noqa: F811
    h = live.hub
    token = await h.make("node-mini", scopes=["hub:read", "agents:spawn"])
    node = HubNode(
        settings(tmp_path, hub_url=live.base, heartbeat_s=0.1), lambda: token, FakeRunner()
    )
    stop = asyncio.Event()
    task = asyncio.create_task(node.run_forever(stop))

    async def connected():
        row = await h.db.fetchone(
            "SELECT connected, connection_kind FROM presence WHERE agent_id='node-mini'"
        )
        return bool(row and row["connected"] and row["connection_kind"] == "ws")

    await wait_for(connected)
    assert node.connects == 1
    # the hub's own list shows the machine online (effective presence)
    rows = (await h.client.get("/v1/agents?kind=sdk_worker", headers=h.h(h.admin))).json()
    assert [r["presence"]["status"] for r in rows if r["id"] == "node-mini"] == ["idle"]
    stop.set()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    async def gone():
        row = await h.db.fetchone("SELECT connected FROM presence WHERE agent_id='node-mini'")
        return row["connected"] == 0

    await wait_for(gone)


async def test_a_bad_token_never_connects_and_keeps_trying_with_backoff(live, tmp_path):  # noqa: F811
    delays = []
    stop = asyncio.Event()

    async def sleep(d):
        delays.append(d)
        if len(delays) >= 2:
            stop.set()
        await asyncio.sleep(0)

    node = HubNode(
        settings(tmp_path, hub_url=live.base), lambda: "ahk_wrong", FakeRunner(), sleep=sleep
    )
    await node.run_forever(stop)
    assert node.connects == 0 and delays == [1.0, 2.0]
