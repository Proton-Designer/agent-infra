"""scripts/selftest_task.py (TASK-133): the worker-free task round trip against the real in-process hub."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from hub.mcp import compact
from tests.mcp.conftest import Env, parse, with_env

SPEC_PATH = Path(__file__).resolve().parents[2] / "scripts" / "selftest_task.py"
SPEC = importlib.util.spec_from_file_location("selftest_task", SPEC_PATH)
assert SPEC is not None and SPEC.loader is not None
mod = importlib.util.module_from_spec(SPEC)
sys.modules["selftest_task"] = mod
SPEC.loader.exec_module(mod)


FULL = {compact.FORMAT_HEADER: "full"}  # what main_async sends


async def _check(env: Env, extra: dict[str, str] | None = None) -> list[str]:
    await env.agent("selftest")
    async with env.session("selftest", extra=extra) as s:

        async def call(name: str, args: dict[str, Any]) -> Any:
            res = await s.call_tool(name, args)
            text = getattr(res.content[0], "text", "") if res.content else ""
            if res.is_error:
                raise RuntimeError(f"{name}: {text[:200]}")
            return json.loads(text)

        return await mod.run_check(call, "selftest")


@with_env
async def test_round_trip_passes_with_no_worker_running(env: Env):
    assert await _check(env) == []


@with_env
async def test_the_round_trip_passes_on_a_compact_hub(env: Env):
    """Since HUB_COMMS_FORMAT=compact the history is text lines: the script asks for envelopes on its connection."""
    with pytest.MonkeyPatch.context() as compact_on:
        compact_on.setattr(compact, "FORMAT", "compact")
        assert await _check(env, FULL) == []


@with_env
async def test_the_header_gives_that_connection_envelopes_and_changes_nothing_else(env: Env):
    with pytest.MonkeyPatch.context() as compact_on:
        compact_on.setattr(compact, "FORMAT", "compact")
        await env.agent("a")
        await env.agent("b")
        async with env.session("a") as a:
            assert not (await a.call_tool("send", {"to_agent": "b", "text": "hello"})).is_error
        reads = (
            ("get_history", {"room": "dm:a:b"}),
            ("read_inbox", {"mark_read": False}),
            ("wait_for_message", {"timeout_s": 0, "mark_read": False}),
        )
        for extra, kind in ((None, str), (FULL, dict), ({compact.FORMAT_HEADER: "other"}, str)):
            async with env.session("b", extra=extra) as b:
                for name, args in reads:
                    got = parse(await b.call_tool(name, args))["messages"]
                    assert got and all(isinstance(m, kind) for m in got), (extra, name, got)


@pytest.mark.guard
@pytest.mark.parametrize(
    "script",
    [
        "selftest_task",
        "demo_phase3",
        "demo_roundtrip",
        "outside_test",
        "hub-load",
        "redteam-spectre",
    ],
)
def test_every_script_that_reads_envelopes_over_mcp_asks_for_them(script):
    src = (SPEC_PATH.parent / f"{script}.py").read_text()
    opened = src.count("httpx2.AsyncClient(")
    assert opened and src.count(f'"{compact.FORMAT_HEADER}": "full"') == opened


@pytest.mark.guard
def test_no_other_script_reads_messages_over_mcp_without_asking():
    asks = f'"{compact.FORMAT_HEADER}": "full"'
    compact_on_purpose = {"staging_smoke.py"}  # it checks the compact format itself
    reads = (
        'call("get_history"',
        'call("read_inbox"',
        'call("wait_for_message"',
        '"wait_for_message",',
    )
    for p in SPEC_PATH.parent.glob("*.py"):
        src = p.read_text()
        if p.name not in compact_on_purpose and any(r in src for r in reads):
            assert asks in src, p.name


async def test_a_hub_that_accepts_everything_fails_the_check():
    async def never_raises(name: str, args: dict[str, Any]) -> Any:
        if name == "claim_task":
            return {"state": "working", "assignee_id": "selftest"}
        if name == "post_task":
            return {"id": "x", "state": "submitted"}
        if name == "update_task":
            return {"state": "completed"}
        return {"messages": []}

    problems = await mod.run_check(never_raises, "selftest")
    assert any("second claim" in p for p in problems)
    assert any("moved back to working" in p for p in problems)
    assert any("not in #selftest" in p for p in problems)
