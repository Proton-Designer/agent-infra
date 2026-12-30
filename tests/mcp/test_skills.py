"""NATIVE-FIRST P4: the hub procedures as skills, one source for the plugin and the MCP Skills extension."""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import AsyncIterator

import httpx
import pytest

from hub.delivery import handoffs
from hub.mcp import skills
from tests.mcp.conftest import Env, open_env

VERSION = "2026-07-28"
NAMES = ["hub-directive-brief", "hub-handoff", "hub-standup"]  # offered over MCP too
PLUGIN_ONLY = ["hub-batch"]  # needs a shell and the checkout: of no use to a cloud connector


@pytest.mark.guard
def test_every_plugin_skill_is_well_formed_and_small():
    found = skills.load()
    assert [s["frontmatter"]["name"] for s in found] == sorted(NAMES + PLUGIN_ONLY)
    assert len(list(skills.FOLDER.glob("*/SKILL.md"))) == len(found)  # none silently left out
    for s in found:
        assert len(s["frontmatter"]["description"]) < 300 and len(s["text"]) < skills.MAX_BYTES


@contextlib.asynccontextmanager
async def env_with(tmp_path, on: bool) -> AsyncIterator[tuple[Env, httpx.AsyncClient]]:
    with pytest.MonkeyPatch.context() as m:
        m.setenv("HUB_MCP_SKILLS", "1" if on else "0")
        m.setattr(handoffs, "ON", True)  # write_handoff exists only then
        try:
            async with open_env(tmp_path) as env:
                await env.agent("reader")
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=env.app), base_url="http://127.0.0.1:8700"
                ) as client:
                    yield env, client
        finally:
            skills.configure(False)


async def rpc(env: Env, client: httpx.AsyncClient, method: str, name: str = "", **params):
    meta = {
        "io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    headers = {
        "Authorization": f"Bearer {env.tokens['reader']}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": VERSION,
        "Mcp-Method": method,
        **({"Mcp-Name": name} if name else {}),
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}}
    return (await client.post("/mcp", json=body, headers=headers)).json()


async def test_a_client_lists_gets_and_reads_the_skills(tmp_path):
    async with env_with(tmp_path, True) as (env, client):
        seen = (await rpc(env, client, "server/discover"))["result"]["capabilities"]
        assert skills.IDENTIFIER in seen["extensions"] and "resources" in seen
        listed = (await rpc(env, client, "skills/list"))["result"]["skills"]
        assert [s["frontmatter"]["name"] for s in listed] == NAMES
        assert all("text" not in s for s in listed)  # a listing carries no body
        uri = listed[1]["uri"]
        got = (await rpc(env, client, "skills/get", uri=uri))["result"]["skill"]
        assert got == listed[1]
        read = (await rpc(env, client, "resources/read", uri, uri=uri))["result"]["contents"][0]
        digest = "sha256:" + hashlib.sha256(read["text"].encode()).hexdigest()
        assert digest == got["resources"][0]["digest"]
        bad = await rpc(env, client, "skills/get", uri="skill://nope/SKILL.md")
        assert bad["error"]["code"] == -32602


async def test_off_by_default_nothing_is_declared(tmp_path):
    async with env_with(tmp_path, False) as (env, client):
        seen = (await rpc(env, client, "server/discover"))["result"]["capabilities"]
        assert skills.IDENTIFIER not in seen.get("extensions", {})
        assert "error" in await rpc(env, client, "skills/list")


def test_a_skill_is_offered_only_where_its_tools_exist(monkeypatch):
    from hub.mcp import hub as mcp_hub

    monkeypatch.setattr(skills, "ON", True)
    monkeypatch.setattr(handoffs, "ON", False)
    assert set(skills.NEEDS) == set(NAMES)
    named = {t for need in skills.NEEDS.values() for t in need}
    assert named <= set(mcp_hub.tools.REGISTRY)  # no skill names a tool the hub does not have
    got = skills.extensions(mcp_hub.offered(reduced=False))
    assert got is not None and [x["frontmatter"]["name"] for x in got[0].skills] == [  # type: ignore[attr-defined]
        "hub-directive-brief",
        "hub-standup",
    ]
    assert skills.extensions(mcp_hub.offered(reduced=True)) is None  # a cloud connector: none
