"""scripts/demo_phase3.py against the real in-process hub (MCP for the admin side) and a real Worker with a fake
agent runner: the timeline, PASS, and the three FAIL shapes."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

from tests.mcp.conftest import Env, with_env
from tests.mini_worker.test_worker import FakeRunner, Stack
from workers.mini_worker.runner import Outcome

SPEC_PATH = Path(__file__).resolve().parents[2] / "scripts" / "demo_phase3.py"
SPEC = importlib.util.spec_from_file_location("demo_phase3", SPEC_PATH)
assert SPEC is not None and SPEC.loader is not None
demo = importlib.util.module_from_spec(SPEC)
sys.modules["demo_phase3"] = demo
SPEC.loader.exec_module(demo)


class Answering(FakeRunner):
    """Answers with the marker found in the task text (what a real agent would do), after a short delay."""

    def __init__(self, answer: bool = True, ok: bool = True, delay: float = 1.2) -> None:
        super().__init__(delay=delay)
        self.answer, self.ok = answer, ok

    async def run(self, prompt: str, options: dict[str, Any]) -> Outcome:
        await super().run(prompt, options)
        m = re.search(r"PHASE3-[0-9A-F]{6}", prompt)
        if not self.ok:
            return Outcome(False, code="agent_error")
        return Outcome(
            True,
            text=(m.group(0) if (m and self.answer) else "I cannot help"),
            cost_usd=0.01,
            turns=1,
        )


async def drive(env: Env, runner: FakeRunner, **kw: Any):
    if "poster" not in env.tokens:
        await env.agent("poster")
    await env.agent("mini-worker", "sdk_worker")
    st = Stack(env.app, env.tokens)
    w, _ = st.worker(runner)
    worker = asyncio.create_task(w.run())
    try:
        async with env.session("poster") as s:

            async def call(name: str, args: dict[str, Any]) -> Any:
                res = await s.call_tool(name, args)
                text = getattr(res.content[0], "text", "") if res.content else ""
                assert not res.is_error, text
                return json.loads(text)

            return await demo.run_demo(call, "mini-worker", poll_s=1.0, settle_s=3.0, **kw)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@with_env
async def test_pass_timeline_claimed_busy_completed_and_result_dm(env: Env):
    d = await drive(env, Answering(), timeout_s=30, strict=True)
    assert d.verdict == "PASS", d.problems
    assert {"working", "completed"} <= d.states.keys() and d.busy_at is not None and d.result_ok
    assert d.states["working"] <= d.states["completed"]
    text = demo.render(d)
    assert "task posted to mini-worker" in text and "presence busy" in text and "PASS" in text
    assert "task completed" in text and "result DM" in text


@with_env
async def test_fail_when_the_agent_does_not_answer_the_marker(env: Env):
    d = await drive(env, Answering(answer=False), timeout_s=30)
    assert d.verdict == "FAIL" and any("no result DM" in p for p in d.problems)


@with_env
async def test_fail_when_the_task_fails(env: Env):
    d = await drive(env, Answering(ok=False), timeout_s=30)
    assert d.verdict == "FAIL" and any("failed" in p for p in d.problems)


@with_env
async def test_fail_when_nobody_claims_it(env: Env):
    await env.agent("poster")
    await env.agent(
        "mini-worker", "sdk_worker"
    )  # exists (a task is addressed to it) but no worker process runs
    async with env.session("poster") as s:

        async def call(name: str, args: dict[str, Any]) -> Any:
            res = await s.call_tool(name, args)
            return json.loads(getattr(res.content[0], "text", ""))

        t = [0.0]

        async def sleep(x: float) -> None:
            t[0] += 10

        d = await demo.run_demo(call, "mini-worker", 60, clock=lambda: t[0], sleep=sleep)
    assert d.verdict == "FAIL" and any("never claimed" in p for p in d.problems)


def test_the_task_is_harmless_and_the_token_is_env_only(capsys, monkeypatch):
    monkeypatch.delenv("HUB_TOKEN_ADMIN", raising=False)
    assert demo.main([]) == 2
    assert "HUB_TOKEN_ADMIN" in capsys.readouterr().err
    assert "--token" not in (SPEC_PATH.read_text())


@with_env
async def test_s2_the_demo_does_not_mark_the_posters_unread_messages_as_read(env: Env):
    await env.agent("alice")
    await env.agent("poster")
    async with env.session("alice") as s:  # an unread DM waiting for the admin/poster
        res = await s.call_tool("send", {"to_agent": "poster", "text": "ping, please read me"})
        assert not res.is_error
    db = env.app.state.db

    async def cursors() -> dict[str, int]:
        rows = await db.fetchall(
            "SELECT room_id, last_read_seq FROM members WHERE agent_id='poster'"
        )
        return {r["room_id"]: r["last_read_seq"] for r in rows}

    before = await cursors()
    d = await drive(env, Answering(), timeout_s=30)
    assert d.verdict == "PASS", d.problems  # the DM from the worker was found without consuming it
    after = await cursors()
    assert {k: after[k] for k in before} == before  # nothing the poster had was marked read
    dm = [k for k in after if k.startswith("dm:") and "mini-worker" in k]
    assert not dm or after[dm[0]] == 0  # the worker's result DM is still unread too


def test_n2_the_demo_refuses_a_non_https_non_loopback_url(capsys, monkeypatch):
    monkeypatch.setenv("HUB_TOKEN_ADMIN", "tok")
    for bad in ("http://hub.example.com/mcp", "ftp://127.0.0.1/mcp"):
        assert demo.main(["--url", bad]) == 2
    assert "https or http on a loopback host" in capsys.readouterr().err


def test_n1_the_installer_refuses_a_cleartext_non_loopback_hub_url():
    import subprocess

    script = (
        Path(__file__).resolve().parents[2] / "integrations" / "launchd" / "install-mini-worker.sh"
    )
    for bad in ("http://hub.example.com:8700", "http://127.0.0.1.evil.com", "ftp://127.0.0.1"):
        r = subprocess.run(["bash", str(script), bad], capture_output=True, text=True, timeout=30)
        assert (
            r.returncode == 1
            and "https, or http on a loopback" in r.stderr + "x" * 0
            or "unexpected" in r.stderr
        ), bad
