"""A call that is turned away before a tool runs leaves one audit row: the tool, the reason, never what was in it."""

from __future__ import annotations

import json

import pytest

from hub.mcp import refused
from tests.mcp.conftest import Env, with_env
from tests.public.connector import KINDS, call, door, local, on, raw
from tests.public.test_oauth import MCP_HDR, rig

__all__ = ["on", "rig"]
SECRET = "the-secret-words"
CASES = [  # tool, arguments, the audit action, what the reason must say
    ("get_attachment", {"id": SECRET}, "mcp.get_attachment", "attachment_id: missing"),
    (
        "send",
        {"to_agent": "tenure", "text": SECRET * 1100},
        "mcp.send",
        "text: string_too_long (max_length 16384)",
    ),
    ("send", {"to_agent": "tenure", "message": SECRET}, "mcp.send", "text: missing"),
    ("send", {"to_agent": "tenure", "text": "hi", "data": SECRET}, "mcp.send", "data: dict_type"),
    (
        "send",
        {"to_agent": "tenure", "text": "hi", "mentions": SECRET},
        "mcp.send",
        "mentions: list_type",
    ),
    ("get_history", {"room": SECRET, "limit": SECRET}, "mcp.get_history", "limit: int_parsing"),
    (
        "download_attachment",
        {"attachment_id": SECRET},
        "mcp.download_attachment",
        "no such tool here",
    ),
    (
        "message_status",
        {"message_id": SECRET},
        "mcp.message_status",
        "no such tool here",
    ),  # local agents only
]


async def rows(db):
    return [
        {**dict(r), "detail": json.loads(r["detail"])}
        for r in await db.fetchall(
            "SELECT agent_id, action, target, detail FROM audit_log WHERE action LIKE 'mcp.%' ORDER BY rowid"
        )
    ]


@pytest.mark.parametrize("kind", KINDS)
async def test_each_refused_call_leaves_its_reason_and_not_its_content(rig, on, kind):
    did, tok = await door(rig, kind, "malachi")
    await local(rig)
    for tool, args, action, reason in CASES:
        before = len(await rows(rig.hub.db))
        err, _ = await call(rig, tok, tool, persona="malachi", **args)
        assert err, tool
        new = (await rows(rig.hub.db))[before:]
        assert [(r["agent_id"], r["action"]) for r in new] == [(did, action)], (tool, new)
        assert reason in new[0]["detail"]["error"] and new[0]["detail"]["persona"] == "malachi"
        assert new[0]["detail"]["ok"] is False and SECRET not in json.dumps(new)
    given = next(r for r in await rows(rig.hub.db) if r["action"] == "mcp.get_attachment")
    assert given["detail"]["given"] == ["id", "persona"]


async def test_a_request_over_the_size_limit_leaves_a_row_however_it_is_sent(rig, on):
    did, tok = await door(rig, "chatgpt")
    big = {"to_agent": "tenure", "text": "hi", "data": {"r": SECRET * 5000}}
    code, _, _ = await raw(rig, tok, "tools/call", {"name": "send", "arguments": big})
    assert code == 413

    async def chunks():  # no Content-Length
        for _ in range(3):
            yield b" " * 40_000

    r = await rig.client.post(
        "/mcp", content=chunks(), headers={"Authorization": f"Bearer {tok}", **MCP_HDR}
    )
    assert r.status_code == 413
    got = await rows(rig.hub.db)
    assert [(r["agent_id"], r["action"]) for r in got] == [(did, "mcp.send"), (did, "mcp.unknown")]
    assert all("413" in r["detail"]["error"] for r in got) and SECRET not in json.dumps(got)


async def test_a_flood_of_refused_calls_is_capped_and_counted(rig, on, monkeypatch):
    _, tok = await door(rig, "chatgpt")
    for _ in range(refused.ROWS_PER_MIN + 7):
        await call(rig, tok, "get_attachment", id="x")
    assert len(await rows(rig.hub.db)) == refused.ROWS_PER_MIN
    limiter, _ = rig.hub.app.state.mcp_refused
    limiter.clock = (lambda t: lambda: t + 61)(limiter.clock())
    await call(rig, tok, "get_attachment", id="x")
    assert (await rows(rig.hub.db))[-1]["detail"]["refused_before_and_not_recorded"] == 7


@with_env
async def test_a_local_agents_and_a_voice_agents_refused_calls_are_recorded_too(env: Env):
    await env.agent("alice")
    await env.agent("v", "voice", "local")
    async with env.session("alice") as a, env.session("v") as v:
        assert (await a.call_tool("get_attachment", {"id": "x"})).is_error
        assert (await v.call_tool("send", {"to_agent": "alice", "text": "y" * 1001})).is_error
        assert (await v.call_tool("get_attachment", {"attachment_id": "x"})).is_error
        assert not (await a.call_tool("whoami", {})).is_error
    got = [
        (r["agent_id"], r["action"], r["detail"].get("error", ""))
        for r in await rows(env.app.state.db)
    ]
    assert got[0][:2] == ("alice", "mcp.get_attachment") and got[1][2].startswith(
        "arguments refused: text"
    )
    assert got[2] == ("v", "mcp.get_attachment", "no such tool here") and got[3][1] == "mcp.whoami"
    assert len(got) == 4  # a call that ran has the one row it always had
