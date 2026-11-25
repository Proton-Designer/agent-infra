"""scripts/outside_test.py (TASK-051): reachability with a fake HTTP layer, identity/worker/spectre/node round trips
against the real in-process hub (MCP) with a fake agent runner and a fake Spectre. No network, no real Tailscale."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.mcp.conftest import Env, with_env
from tests.mini_worker.test_demo_phase3 import Answering
from tests.mini_worker.test_worker import Stack

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
SPEC = importlib.util.spec_from_file_location("outside_test", SCRIPTS / "outside_test.py")
assert SPEC is not None and SPEC.loader is not None
ot = importlib.util.module_from_spec(SPEC)
sys.modules["outside_test"] = ot
SPEC.loader.exec_module(ot)

HUB = "https://mini.example.ts.net:8443"


GOOD = {
    f"GET {HUB}/healthz": (200, {}),
    f"GET {HUB}/dashboard": (303, {"location": "/dashboard/login"}),
    "GET https://mini.example.ts.net/dashboard": (404, {}),
    "POST https://mini.example.ts.net/mcp": (401, {}),
}


def http_of(table):
    def http(method: str, url: str):
        key = f"{method} {url}"
        if key not in table:
            raise OSError("unreachable")
        return table[key]

    return http


# ------------------------------------------------------------------ network checks
def test_hub_url_must_be_https_or_loopback_without_credentials():
    assert ot.check_hub_url("https://mini.example.ts.net:8443/") == HUB
    assert ot.check_hub_url("http://127.0.0.1:8700") == "http://127.0.0.1:8700"
    for bad in (
        "http://mini.example.ts.net:8443",
        "ftp://x",
        "https://user:pw@mini.example.ts.net",
        "http://127.0.0.1.evil.com",
    ):
        with pytest.raises(ValueError):
            ot.check_hub_url(bad)


def test_reachability_and_public_checks_pass_on_the_right_answers():
    http = http_of(GOOD)
    assert ot.check_reachable(HUB, http).status == "PASS"
    assert ot.check_public(HUB, http).status == "PASS"
    assert ot.public_base(HUB) == "https://mini.example.ts.net"


@pytest.mark.parametrize(
    "key,val,check,needle",
    [
        (f"GET {HUB}/healthz", (503, {}), "reachable", "503"),
        (f"GET {HUB}/dashboard", (200, {}), "reachable", "expected a 303"),
        (
            f"GET {HUB}/dashboard",
            (303, {"location": "https://evil/"}),
            "reachable",
            "expected a 303",
        ),
        ("GET https://mini.example.ts.net/dashboard", (200, {}), "public", "must be 404"),
        ("POST https://mini.example.ts.net/mcp", (200, {}), "public", "must be 401"),
    ],
)
def test_wrong_answers_fail_with_a_reason(key, val, check, needle):
    t = dict(GOOD)
    t[key] = val
    row = getattr(ot, "check_" + check)(HUB, http_of(t))
    assert row.status == "FAIL" and needle in row.detail


def test_an_unreachable_hub_or_public_endpoint_fails_without_a_traceback():
    assert "OSError" in ot.check_reachable(HUB, http_of({})).detail
    assert ot.check_public(HUB, http_of({})).status == "FAIL"


def test_tailnet_check_uses_the_cli_when_present_and_skips_otherwise(monkeypatch):
    monkeypatch.setattr(ot, "find_tailscale", lambda: None)
    assert ot.check_tailnet("mini", lambda c: (0, "")).status == "SKIP"
    monkeypatch.setattr(ot, "find_tailscale", lambda: "/usr/bin/tailscale")
    assert ot.check_tailnet("mini", lambda c: (0, "100.1.1.1 mini ayman@ linux -")).status == "PASS"
    assert ot.check_tailnet("mini", lambda c: (0, "100.1.1.2 other")).status == "FAIL"
    assert ot.check_tailnet("mini", lambda c: (1, "")).status == "FAIL"


# ------------------------------------------------------------------ hub round trips
async def make_call(env: Env, who: str):
    s_cm = env.session(who)
    s = await s_cm.__aenter__()

    async def call(name: str, args: dict[str, Any]) -> Any:
        res = await s.call_tool(name, args)
        text = getattr(res.content[0], "text", "") if res.content else ""
        if res.is_error:
            raise RuntimeError("tool error")
        return json.loads(text)

    return call, s_cm


@with_env
async def test_identity_requires_a_local_or_owner_token_and_reports_who(env: Env):
    await env.agent("me")
    await env.agent("pub1", "chatgpt", "public")
    call, cm = await make_call(env, "me")
    try:
        row, who = await ot.check_identity(call)
        assert row.status == "PASS" and who == "me"
    finally:
        await cm.__aexit__(None, None, None)
    call, cm = await make_call(env, "pub1")
    try:
        row, _ = await ot.check_identity(call)
        assert row.status == "FAIL" and "local or owner" in row.detail
    finally:
        await cm.__aexit__(None, None, None)


async def fake_spectre(env: Env, mode: str):
    """Plays Spectre: waits for a DM from `me`, then answers (or not, or with an old/irrelevant message)."""
    async with env.session("spectre") as s:
        for _ in range(100):
            res = await s.call_tool("wait_for_message", {"timeout_s": 1})
            msgs = json.loads(getattr(res.content[0], "text", "{}")).get("messages", [])
            dm = [m for m in msgs if m["from"]["id"] == "me"]
            if not dm:
                continue
            marker = re.search(r"OUTSIDE-[0-9A-F]{6}", dm[0]["content"]).group(0)  # type: ignore[union-attr]
            if mode == "answer":
                await s.call_tool("send", {"room": dm[0]["room"], "text": "received"})
            elif mode == "marker":
                await s.call_tool("send", {"room": dm[0]["room"], "text": f"pong {marker}"})
            elif mode == "irrelevant":
                await s.call_tool("send", {"room": dm[0]["room"], "text": "hello, unrelated"})
            return


async def spectre_case(env: Env, mode: str, dm: bool = False):
    await env.agent("me")
    await env.agent("spectre", "spectre", "external")
    async with env.app.state.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, notify, joined_at) VALUES ('room-general','spectre','member','all','2026-01-01T00:00:00.000Z')"
        )
        # spectre now starts open (TASK-121): state the policy under test explicitly
        await c.execute(
            "UPDATE agents SET contact_policy=? WHERE id='spectre'",
            ("open" if dm else "contacts_only",),  # open: the DM itself is allowed
        )
    call, cm = await make_call(env, "me")
    t = [0.0]

    async def sleep(x: float) -> None:
        t[0] += x
        await asyncio.sleep(0.05)

    try:
        bot = asyncio.create_task(fake_spectre(env, mode))
        row = await ot.check_spectre(call, "me", 30.0, poll_s=1.0, clock=lambda: t[0], sleep=sleep)
        bot.cancel()
        await asyncio.gather(bot, return_exceptions=True)
    finally:
        await cm.__aexit__(None, None, None)
    return row


@with_env
async def test_spectre_answers_received(env: Env):
    row = await spectre_case(env, "answer")
    assert row.status == "PASS", row.detail
    blob = json.dumps([row.detail, row.timeline])
    assert '"received' not in blob and "(text not shown)" in blob  # the reply text is never printed


@with_env
async def test_spectre_dm_path_when_the_policy_is_open_and_mention_fallback_when_it_is_not(
    env: Env,
):
    dm = await spectre_case(env, "answer", dm=True)
    assert dm.status == "PASS" and "by DM" in dm.detail and "DM was refused" not in dm.detail


@with_env
async def test_spectre_fallback_names_the_path(env: Env):
    row = await spectre_case(
        env, "answer"
    )  # external agents default to contacts_only: the DM is refused
    assert row.status == "PASS" and "mention in #general (the DM was refused)" in row.detail


@with_env
async def test_spectre_answers_with_the_marker(env: Env):
    assert (await spectre_case(env, "marker")).status == "PASS"


@with_env
async def test_spectre_answering_something_unrelated_is_a_fail(env: Env):
    row = await spectre_case(env, "irrelevant")
    assert row.status == "FAIL" and "no reply from spectre" in row.detail


@with_env
async def test_spectre_silent_is_a_fail(env: Env):
    assert (await spectre_case(env, "silent")).status == "FAIL"


@with_env
async def test_an_old_spectre_message_does_not_count_as_the_reply(env: Env):
    await env.agent("me")
    await env.agent("spectre", "spectre", "external")
    async with env.app.state.db.write() as c:
        await c.execute("UPDATE agents SET contact_policy='open' WHERE id='spectre'")
    call, cm = await make_call(env, "me")
    async with env.session(
        "me"
    ) as s0:  # an earlier exchange: me -> spectre, spectre says "received" long ago
        assert not (
            await s0.call_tool("send", {"to_agent": "spectre", "text": "earlier ping"})
        ).is_error
    async with env.session("spectre") as s1:
        assert not (
            await s1.call_tool("send", {"room": "dm:me:spectre", "text": "received (old)"})
        ).is_error
    t = [0.0]

    async def sleep(x: float) -> None:
        t[0] += x
        await asyncio.sleep(0.02)

    try:
        row = await ot.check_spectre(call, "me", 10.0, poll_s=1.0, clock=lambda: t[0], sleep=sleep)
    finally:
        await cm.__aexit__(None, None, None)
    assert row.status == "FAIL" and "no reply from spectre" in row.detail


@with_env
async def test_node_check(env: Env):
    await env.agent("me")
    call, cm = await make_call(env, "me")
    try:
        assert (await ot.check_node(call)).status == "FAIL"  # no node-* agent
        await env.agent("node-mini", "sdk_worker")
        async with env.app.state.db.write() as c:
            await c.execute("UPDATE agents SET machine='mini' WHERE id='node-mini'")
        assert (await ot.check_node(call)).status == "FAIL"  # registered but offline
        async with env.app.state.db.write() as c:
            await c.execute(
                "UPDATE presence SET status='idle', heartbeat_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), connected=1 WHERE agent_id='node-mini'"
            )
        assert (await ot.check_node(call)).status == "PASS"
    finally:
        await cm.__aexit__(None, None, None)


@with_env
async def test_worker_round_trip_through_the_real_hub_and_demo_logic(env: Env):
    await env.agent("me")
    await env.agent("mini-worker", "sdk_worker")
    st = Stack(env.app, env.tokens)
    w, _ = st.worker(Answering())
    worker = asyncio.create_task(w.run())
    call, cm = await make_call(env, "me")
    try:
        row = await ot.check_worker(call, "me", "mini-worker", 40.0, poll_s=1.0, settle_s=3.0)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await cm.__aexit__(None, None, None)
    assert row.status == "PASS", row.detail
    assert any("task posted to mini-worker" in x for x in row.timeline) and any(
        "completed" in x for x in row.timeline
    )


# ------------------------------------------------------------------ driver and script
def test_render_table_and_exit_semantics():
    rows = [
        ot.Row("a", "PASS", "ok"),
        ot.Row("b", "SKIP", "no cli"),
        ot.Row("c", "FAIL", "bad", ["  +1.0s x"]),
    ]
    text = ot.render(rows)
    assert "OVERALL: FAIL" in text and "c  FAIL" in text and "+1.0s x" in text
    assert "OVERALL: PASS" in ot.render(rows[:2])
    assert "OVERALL: FAIL" in ot.render([])  # a run that checked nothing did not pass


async def test_run_all_stops_after_identity_fails_and_honours_the_skips(monkeypatch):
    monkeypatch.setattr(ot, "find_tailscale", lambda: None)
    calls: list[str] = []

    async def call(name: str, args: dict[str, Any]) -> Any:
        calls.append(name)
        if name == "whoami":
            return {"id": "x", "tier": "public"}
        raise AssertionError("must not be called")

    a = argparse.Namespace(
        hub=HUB,
        skip_worker=False,
        skip_spectre=False,
        node=True,
        worker="mini-worker",
        worker_timeout_s=5,
    )
    rows = await ot.run_all(a, call, http_of(GOOD), lambda c: (0, ""))
    assert [r.name for r in rows] == ["tailnet", "reachable", "public", "identity"] and calls == [
        "whoami"
    ]
    rows = await ot.run_all(a, None, http_of(GOOD), lambda c: (0, ""))  # no MCP session at all
    assert len(rows) == 3


def test_main_refuses_a_cleartext_hub_and_a_missing_token_and_never_prints_a_token(
    capsys, monkeypatch
):
    monkeypatch.setenv("HUB_TOKEN_OUTSIDE", "ahk_SECRETTOKENVALUE123")
    assert ot.main(["--hub", "http://mini.example.ts.net:8443"]) == 2
    monkeypatch.delenv("HUB_TOKEN_OUTSIDE")
    assert ot.main(["--hub", HUB]) == 2
    err = capsys.readouterr().err
    assert "SECRETTOKEN" not in err and "HUB_TOKEN_OUTSIDE" in err


def test_the_shell_wrapper_needs_a_token_and_has_no_token_on_a_command_line(tmp_path):
    src = (SCRIPTS / "outside-test.sh").read_text()
    assert "HUB_TOKEN_OUTSIDE" in src and "-w 2>/dev/null" in src and "--token" not in src
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "security").write_text("#!/bin/sh\nexit 44\n")
    (fake_bin / "security").chmod(0o755)
    env = {"PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(tmp_path)}
    r = subprocess.run(
        ["bash", str(SCRIPTS / "outside-test.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 2 and "setup-macbook.sh" in r.stderr


async def test_task_133_a_retired_worker_is_skipped_not_failed():
    async def call(name, args):
        assert name == "list_agents"
        return {"agents": [{"id": "someone-else"}]}

    row = await ot.check_worker(call, "me", "mini-worker", 5.0)
    assert row.status == "SKIP" and "retired" in row.detail
