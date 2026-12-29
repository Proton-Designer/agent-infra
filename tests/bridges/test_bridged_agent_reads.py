"""The agent behind a bridge never asks the hub for its messages: the bridge carries them (or rings) and brings its answers back. Whoever
writes to it must not be told that nobody reads it (hub/messages/forward.py, has_read)."""

import asyncio

import pytest

from hub.messages import forward
from tests.bridges import test_email, test_slack_bridge, test_slack_doorbell

OLD = "2020-01-01T00:00:00.000Z"


async def _dm(hub) -> dict:
    token = await hub.make("carol")
    r = await hub.client.post("/v1/dm/spectre/messages", headers=hub.h(token), json={"body": "hi"})
    assert r.status_code < 300, r.text
    return r.json().get("delivery", {})


@pytest.mark.parametrize("which", ["slack bridge", "slack doorbell", "e-mail bridge"])
async def test_an_agent_behind_a_running_bridge_is_read(hub, tmp_path, which):
    if which == "slack bridge":
        bridge = (await test_slack_bridge.setup(hub, tmp_path))[0]
    elif which == "slack doorbell":
        bridge = (await test_slack_doorbell.setup(hub, tmp_path))[0]
    else:
        bridge = (await test_email.setup(hub))[0]
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET created_at=?, contact_policy='open' WHERE id='spectre'", (OLD,)
        )
    assert not await forward.has_read(hub.db, "spectre")
    run = asyncio.create_task(bridge.run(hub.app.state.notifier))
    try:
        async with asyncio.timeout(10):
            while not await forward.has_read(hub.db, "spectre"):  # noqa: ASYNC110
                await asyncio.sleep(0.02)
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    assert (await _dm(hub)).get("state") != "unreachable"


async def test_without_a_bridge_its_sender_is_told(hub, tmp_path):
    await test_slack_bridge.setup(hub, tmp_path)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET created_at=?, contact_policy='open' WHERE id='spectre'", (OLD,)
        )
    assert (await _dm(hub))["state"] == "unreachable"
