"""Gemini-safe tool schemas (TASK-111): kind `gemini` clients get the reduced tool set with schemas free of the keywords Gemini's function
declarations reject; everyone else is unchanged; arguments are still validated by the hub's own models."""

import json

from hub.mcp.gemini_schema import clean
from tests.mcp.conftest import Env, parse, with_env

FORBIDDEN = {
    "anyOf",
    "oneOf",
    "allOf",
    "additionalProperties",
    "default",
    "title",
    "$schema",
    "$defs",
    "$ref",
}


def keys(node, found=None):
    found = set() if found is None else found
    if isinstance(node, dict):
        for k, v in node.items():
            found.add(k)
            if k != "properties":
                keys(v, found)
            else:
                for sub in v.values():  # property NAMES are not keywords
                    keys(sub, found)
    elif isinstance(node, list):
        for x in node:
            keys(x, found)
    return found


def test_clean_unions_defaults_titles_and_type_lists():
    src = {
        "title": "sendArguments",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "room": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": "room id",
                "title": "Room",
            },
            "n": {"type": ["integer", "null"], "minimum": 1, "maximum": 5, "default": 3},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": True,
                    "properties": {"k": {"type": "string"}},
                },
                "maxItems": 50,
            },
            "text": {"type": "string", "minLength": 1, "maxLength": 100, "title": "Text"},
        },
        "required": ["text"],
    }
    got = clean(src)
    assert not (keys(got) & FORBIDDEN), keys(got) & FORBIDDEN
    assert got["properties"]["room"] == {
        "type": "string",
        "nullable": True,
        "description": "room id",
    }
    assert got["properties"]["n"] == {
        "type": "integer",
        "nullable": True,
        "minimum": 1,
        "maximum": 5,
    }
    assert got["properties"]["items"]["maxItems"] == 50 and got["properties"]["items"]["items"][
        "properties"
    ]["k"] == {"type": "string"}
    assert got["properties"]["text"] == {"type": "string", "minLength": 1, "maxLength": 100}
    assert got["required"] == ["text"] and got["type"] == "object"
    assert src["properties"]["room"]["anyOf"]  # the input is not mutated


@with_env
async def test_gemini_agent_gets_clean_schemas_and_can_call_tools(env: Env):
    await env.agent("gem", "gemini", "public")
    await env.agent("plain", "chatgpt", "public")
    async with env.session("gem") as g, env.session("plain") as p:
        gem_tools = (await g.list_tools()).tools
        plain_tools = (await p.list_tools()).tools
        assert {t.name for t in gem_tools} == {t.name for t in plain_tools} and len(gem_tools) >= 12
        for t in gem_tools:
            assert not (keys(t.input_schema) & FORBIDDEN), (
                t.name,
                keys(t.input_schema) & FORBIDDEN,
            )
            assert t.output_schema is None, t.name
        # other clients are untouched
        assert any("anyOf" in json.dumps(t.input_schema) for t in plain_tools)
        assert any(t.output_schema for t in plain_tools)
        who = parse(await g.call_tool("whoami", {}))
        assert who["id"] == "gem"
        assert not (await g.call_tool("list_rooms", {})).is_error
        # advertised schema was loosened, validation was not
        bad = await g.call_tool("send", {"room": "#general", "text": ""})
        assert bad.is_error
        wrong_type = await g.call_tool("get_history", {"room": "#general", "limit": "lots"})
        assert wrong_type.is_error


@with_env
async def test_gemini_kind_on_a_local_tier_keeps_the_full_tool_list(env: Env):
    await env.agent("gem-local", "gemini", "local")
    async with env.session("gem-local") as s:
        assert len((await s.list_tools()).tools) >= 20


def test_open_nested_objects_are_not_advertised_to_gemini():
    """2026-11-23: Gemini refused the whole tool list over `send.data` ({"type": "object"} without properties)."""
    from hub.mcp.gemini_schema import clean_tool

    schema = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "data": {
                "anyOf": [{"type": "object", "additionalProperties": True}, {"type": "null"}],
                "default": None,
            },
            "list": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"meta": {"type": "object"}, "a": {"type": "string"}},
                },
            },
        },
        "required": ["text", "data"],
    }
    out = clean_tool(schema)
    assert set(out["properties"]) == {"text", "list"} and out["required"] == ["text"]
    assert set(out["properties"]["list"]["items"]["properties"]) == {"a"}
