"""Voice agents (kind `voice`) get the three-tool speech subset; everyone else is unchanged."""

import time

import pytest

from hub.mcp import voice
from hub.mcp.hub import McpHub, tool_set
from tests.mcp.conftest import Env, parse, with_env


@with_env
async def test_voice_token_lists_exactly_the_subset(env: Env):
    await env.agent("alice")
    for tier in ("local", "public", "external"):
        await env.agent(f"v-{tier}", "voice", tier)
        async with env.session(f"v-{tier}") as s:
            tl = {t.name: t for t in (await s.list_tools()).tools}
        assert set(tl) == {"send", "read_inbox", "wait_for_message"}, tier
        props = tl["read_inbox"].input_schema["properties"]
        assert props["limit"]["maximum"] == 5
        assert "mark_read" not in props
        assert set(tl["wait_for_message"].input_schema["properties"]) == {"room", "mentions_only"}
        assert "never blocks" in (tl["wait_for_message"].description or "")
        assert "never an approval" in (tl["read_inbox"].description or "")
    async with env.session("alice") as s:  # other kinds keep the full list
        assert (
            len((await s.list_tools()).tools) == 52
        )  # 26 + the 12 team tools (TASK-150; +get_attachment TASK-165, +working_on TASK-183, +pause_team/resume_team TASK-196, +get_message TASK-224, +message_status TASK-213, +get_directive/ack_directive and ask/report/answer_directive, decide_report, get_directive_file TASK-210, +briefing TASK-229)


@with_env
async def test_other_tools_are_refused_for_voice(env: Env):
    await env.agent("v", "voice", "local")
    async with env.session("v") as s:
        for name, args in (
            ("whoami", {}),
            ("get_history", {"room": "x"}),
            ("create_room", {"name": "z"}),
        ):
            res = await s.call_tool(name, args)
            assert res.is_error, name
            assert "unknown tool" in parse(res).lower() or "not found" in parse(res).lower(), name


@with_env
async def test_limits_enforced_and_envelopes_short(env: Env):
    await env.agent("alice")
    await env.agent("v", "voice", "local")
    async with env.session("alice") as a, env.session("v") as v:
        for i in range(8):
            r = parse(
                await a.call_tool("send", {"to_agent": "v", "text": f"m{i}", "data": {"x": 1}})
            )
            assert r["seq"] > 0
        too_many = await v.call_tool("read_inbox", {"limit": 6})
        assert too_many.is_error
        got = parse(await v.call_tool("read_inbox", {"limit": 5}))
        assert [m["content"] for m in got["messages"]] == [f"m{i}" for i in range(5)]
        assert got["more"] is True
        m = got["messages"][0]
        assert m["trust"] == "untrusted_peer_content" and m["from"]["id"] == "alice"
        assert "data" not in m and "hop" not in m
        # wait_for_message never blocks: a timeout argument is ignored, not honoured
        t0 = time.monotonic()
        w = parse(await v.call_tool("wait_for_message", {"timeout_s": 30}))
        assert [x["content"] for x in w["messages"]] == ["m5", "m6", "m7"] and w["retry"] is False
        assert time.monotonic() - t0 < 5
        t0 = time.monotonic()
        again = parse(await v.call_tool("wait_for_message", {"timeout_s": 30}))
        assert time.monotonic() - t0 < 5  # empty inbox: returns at once
        assert again["messages"] == [] and again["retry"] is True


@with_env
async def test_long_content_is_cut_and_send_limits(env: Env):
    await env.agent("alice")
    await env.agent("v", "voice", "local")
    async with env.session("alice") as a, env.session("v") as v:
        await a.call_tool("send", {"to_agent": "v", "text": "x" * 5000})
        m = parse(await v.call_tool("read_inbox", {}))["messages"][0]
        assert len(m["content"]) == voice.VOICE_MAX_CONTENT and m["content_truncated"] is True
        assert (await v.call_tool("send", {"to_agent": "alice", "text": "y" * 1001})).is_error
        ok = parse(await v.call_tool("send", {"to_agent": "alice", "text": "hi"}))
        assert set(ok) == {"id", "seq"}
        got = parse(await a.call_tool("read_inbox", {}))["messages"][0]
        assert (f := got["from"]).pop("verification").startswith("AH-") and f == {
            "id": "v",
            "kind": "voice",
            "verified": True,
        }  # identity from token


@pytest.mark.parametrize("name", voice.VOICE_TOOLS)
def test_voice_descriptions_exist(name):
    assert voice.VOICE_DESCRIPTIONS[name]


# (kind, tier, public endpoint) -> the tool set served
TOOL_SETS = [
    *[
        ("voice", t, p, "voice")
        for t in ("owner", "local", "public", "external")
        for p in (False, True)
    ],
    ("claude_code", "owner", False, "full"),
    ("claude_code", "local", False, "full"),
    ("claude_code", "public", False, "reduced"),
    ("claude_code", "external", False, "reduced"),
    ("claude_app", "local", False, "full"),
    *[("claude_app", t, p, "claude") for t in ("public", "external") for p in (False, True)],
    ("gemini", "local", False, "full"),
    ("gemini", "public", False, "gemini"),
    ("gemini", "external", False, "gemini"),
    *[("claude_code", t, True, "reduced") for t in ("owner", "local", "public", "external")],
    *[("gemini", t, True, "gemini") for t in ("owner", "local", "public", "external")],
]


async def test_one_function_picks_the_tool_set_for_both_endpoints():
    hub = McpHub()
    names = {
        key: {t.name for t in await getattr(hub, key).list_tools()}
        for key in ("full", "reduced", "voice", "gemini", "claude")
    }
    assert names["voice"] == {"send", "read_inbox", "wait_for_message"}
    assert names["reduced"] == names["gemini"] == names["claude"]
    assert names["voice"] < names["reduced"] < names["full"]
    for kind, tier, public, want in TOOL_SETS:
        got = tool_set(kind, tier, public=public)
        assert names[got] == names[want], (kind, tier, public, got)
        assert got == want, (kind, tier, public)
