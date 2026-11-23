"""scripts/selftest_task.py (TASK-133): the worker-free task round trip against the real in-process hub."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from tests.mcp.conftest import Env, with_env

SPEC_PATH = Path(__file__).resolve().parents[2] / "scripts" / "selftest_task.py"
SPEC = importlib.util.spec_from_file_location("selftest_task", SPEC_PATH)
assert SPEC is not None and SPEC.loader is not None
mod = importlib.util.module_from_spec(SPEC)
sys.modules["selftest_task"] = mod
SPEC.loader.exec_module(mod)


async def _check(env: Env) -> list[str]:
    await env.agent("selftest")
    async with env.session("selftest") as s:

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
    assert any("not in #work-queue" in p for p in problems)
