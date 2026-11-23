"""The whole wake path on a real hub: DM -> dispatcher -> hub_node over its WebSocket -> argv ->
wake_result -> wake_log. Uses the real hub app (uvicorn) and a real HubNode with a fake runner."""

import asyncio
import json

from hub.agents import service
from hub_node.actions import PROMPT
from hub_node.client import HubNode
from tests.delivery.conftest import live  # noqa: F401
from tests.hub_node.test_client import FakeRunner, register_session, settings

SESSION = "3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5a6b"


async def wait_for(cond, wait_s=8.0):
    end = asyncio.get_running_loop().time() + wait_s
    while not await cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


async def test_a_dm_resumes_the_sleeping_session_through_hub_node(live, tmp_path):  # noqa: F811
    h = live.hub
    home = tmp_path.resolve() / "home"
    (home / ".claude-b").mkdir(parents=True)
    (home / "proj").mkdir()
    register_session(home, agent_id="cc-sleeper")
    node_token = await h.make("node-mini", scopes=["hub:read"])  # a listener needs nothing more
    runner = FakeRunner()
    node = HubNode(
        settings(home, hub_url=live.base, heartbeat_s=3600.0), lambda: node_token, runner
    )
    stop = asyncio.Event()
    task = asyncio.create_task(node.run_forever(stop))

    async def node_up():
        row = await h.db.fetchone("SELECT connected FROM presence WHERE agent_id='node-mini'")
        return bool(row and row["connected"])

    await wait_for(node_up)

    target = {"session_id": SESSION}
    await service.create_permanent(
        h.db, "test", id="cc-sleeper", kind="claude_code", tier="local",
        scopes=["hub:read", "hub:send"], machine="mini", wake={"type": "resume", "target": target},
    )  # fmt: skip
    sender = await h.make("sender", scopes=["hub:read", "hub:send"])
    r = await h.client.post(
        "/v1/dm/cc-sleeper/messages",
        headers=h.h(sender),
        json={"body": "ZZSecretBody please review"},
    )
    assert r.status_code == 201

    async def ran():
        return len(runner.calls) == 1

    await wait_for(ran)
    argv, env, cwd, _ = runner.calls[0]
    assert argv[:5] == [
        "/opt/homebrew/bin/claude",
        "-p",
        PROMPT,
        "--resume",
        SESSION,
    ]
    assert cwd == str(home / "proj") and env["CLAUDE_CONFIG_DIR"] == str(home / ".claude-b")
    assert "--strict-mcp-config" in argv and argv[argv.index("--tools") + 1] == ""
    assert "ZZSecretBody" not in json.dumps(runner.calls)  # the wake carried no content

    async def logged_ok():
        row = await h.db.fetchone(
            "SELECT ok, error, type FROM wake_log WHERE agent_id='cc-sleeper'"
        )
        return bool(row and row["ok"] == 1 and row["error"] is None)

    await wait_for(logged_ok)  # the node's wake_result frame reached the hub
    stop.set()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    # node gone: the next wake (after the interval) is logged as node_offline, nothing runs
    async def offline():
        row = await h.db.fetchone("SELECT connected FROM presence WHERE agent_id='node-mini'")
        return row["connected"] == 0

    await wait_for(offline)
    d = h.app.state.wake
    d._last_fired.clear()  # skip the 60 s interval for the test
    r = await h.client.post(
        "/v1/dm/cc-sleeper/messages", headers=h.h(sender), json={"body": "again"}
    )
    assert r.status_code == 201

    async def offline_logged():
        rows = await h.db.fetchall(
            "SELECT error FROM wake_log WHERE agent_id='cc-sleeper' ORDER BY at"
        )
        return [x["error"] for x in rows][-1:] == ["node_offline"]

    await wait_for(offline_logged)
    assert len(runner.calls) == 1
