"""A cloud connector on the PUBLIC endpoint, as its app calls it: a real OAuth token, raw JSON-RPC, and a local agent to talk to."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hub.agents import personas
from hub.agents import service as agents
from tests.public.test_oauth import MCP_HDR

KINDS = ("chatgpt", "claude_app", "gemini", "perplexity")


@pytest.fixture
def on():
    personas.configure(True)
    yield
    personas.configure(False)


async def door(rig: Any, kind: str = "chatgpt", *names: str) -> tuple[str, str]:
    """(agent id, access token) of a new connector, with these personas behind it."""
    rid, secret, _ = await rig.start()
    aid = await rig.approve(rid, scopes=("hub:read", "hub:send", "hub:tasks"), kind=kind)
    token = (await rig.exchange(await rig.code(rid, secret))).json()["access_token"]
    for n in names:
        await personas.create(rig.hub.db, "ayman", n, aid)
    return aid, token


async def raw(rig: Any, token: str, method: str, params: dict[str, Any]) -> tuple[int, Any, int]:
    """(HTTP status, the JSON-RPC answer, bytes of the answer)."""
    r = await rig.client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"Authorization": f"Bearer {token}", **MCP_HDR},
    )
    text = r.text
    if r.headers["content-type"].startswith("text/event-stream"):
        text = next(x[6:] for x in text.splitlines() if x.startswith("data: ") and len(x) > 10)
    return r.status_code, json.loads(text), len(r.content)


async def result(rig: Any, token: str, tool: str, **args: Any) -> dict[str, Any]:
    code, doc, _ = await raw(rig, token, "tools/call", {"name": tool, "arguments": args})
    assert code == 200, doc
    return doc["result"]


async def call(rig: Any, token: str, tool: str, **args: Any) -> tuple[bool, Any]:
    """(was it an error, the answer as JSON or the error text)."""
    res = await result(rig, token, tool, **args)
    text = res["content"][0]["text"]
    return bool(res.get("isError")), text if res.get("isError") else json.loads(text)


async def local(rig: Any, name: str = "tenure", machine: str | None = None) -> dict[str, str]:
    """A local agent's headers for the private REST API."""
    made = await agents.create_permanent(
        rig.hub.db, None, id=name, kind="claude_code", tier="local", machine=machine,
        scopes=["hub:read", "hub:send", "hub:tasks", "hub:rooms"],
    )  # fmt: skip
    return {"Authorization": f"Bearer {made.token}"}


async def attach(rig: Any, hdr: dict[str, str], where: str, name: str, data: bytes, mime: str, **msg: Any) -> tuple[Any, Any]:  # fmt: skip
    """Upload to `where` (dm/<agent> or rooms/<id>) and send it: (upload, sent)."""
    up = await rig.private.post(
        f"/v1/{where}/attachments", files={"file": (name, data, mime)}, headers=hdr
    )
    assert up.status_code == 201, up.text
    sent = await rig.private.post(
        f"/v1/{where}/messages",
        json={"body": "a file", "attachments": [up.json()["id"]], **msg},
        headers=hdr,
    )
    assert sent.status_code == 201, sent.text
    return up.json(), sent.json()
