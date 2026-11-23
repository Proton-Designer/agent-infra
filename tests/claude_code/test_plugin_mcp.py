"""TASK-093: the plugin's hub MCP server must start from ANY working folder. Found in a live red-team (TASK-091): the manifest
ran `uv run --project $HUB_REPO python -m hub_channel`, and `--project` does not change the working directory, so from a
project folder other than the repo `python -m hub_channel` died ("No module named hub_channel") and the session had no hub
tools. These tests launch the configured command exactly as Claude Code would (placeholders expanded from the environment)
from a temp cwd. The older hub_channel tests start the module with cwd=repo, which is why they could not see it."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

import pytest

from tests.claude_code.test_hooks import PLUGIN, SCRIPT, Env, setup
from tests.hub_channel.test_live import Child, live_hub

REPO = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(
    shutil.which("uv") is None, reason="uv is needed to launch the configured MCP command"
)


def configured_argv(env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """The manifest's `hub` server as argv + env, with ${NAME} and ${NAME:-default} expanded like Claude Code does."""
    server = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())["mcpServers"][
        "hub"
    ]

    def expand(text: str) -> str:
        return re.sub(
            r"\$\{(\w+)(?::-([^}]*))?\}", lambda m: env.get(m.group(1)) or (m.group(2) or ""), text
        )

    return [server["command"], *(expand(a) for a in server["args"])], {
        k: expand(v) for k, v in server.get("env", {}).items()
    }


async def launch(argv: list[str], env: dict[str, str], cwd: Path) -> Child:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=env, cwd=cwd,
    )  # fmt: skip
    return Child(proc)


def child_env(hub_url: str, sessions: Path, **extra: str) -> dict[str, str]:
    e = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("HUB_", "VIRTUAL_ENV", "PYTHONPATH"))
    }
    e.update(HUB_REPO=str(REPO), CLAUDE_CODE_SESSION_ID="sess-1", HUB_SESSION_DIR=str(sessions),
             HUB_CHANNEL_WAIT_S="5", HUB_CHANNEL_TOKEN_WAIT_S="3")  # fmt: skip
    e.update(extra)
    return e


async def test_the_configured_mcp_command_lists_the_hub_tools_from_a_temp_working_folder(tmp_path):
    other = tmp_path / "some-other-project"
    other.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir(mode=0o700)
    async with live_hub(tmp_path) as hub:
        token = await hub.agent("alice")
        (sessions / "sess-1.token").write_text(token)
        (sessions / "sess-1.token").chmod(0o600)
        base = child_env(hub.url, sessions)
        argv, extra = configured_argv({**base, "HUB_URL": hub.url})
        assert (
            str(REPO) in argv and "--directory" in argv
        )  # the placeholder was expanded from HUB_REPO
        child = await launch(
            argv, {**base, **extra, "HUB_URL": hub.url, "HUB_CHANNEL_PUSH": "0"}, other
        )
        try:
            await child.handshake()
            names = {t["name"] for t in (await child.request("tools/list"))["result"]["tools"]}
            assert {"send", "read_inbox", "wait_for_message", "whoami"} <= names
            who = (await child.request("tools/call", {"name": "whoami", "arguments": {}}))["result"]
            assert (
                json.loads(who["content"][0]["text"])["id"] == "alice"
            )  # and it really talks to the hub
        finally:
            await child.close()


async def test_positive_control_the_old_project_flag_config_fails_from_that_folder(tmp_path):
    other = tmp_path / "some-other-project"
    other.mkdir()
    argv = [
        "uv",
        "run",
        "--project",
        str(REPO),
        "python",
        "-m",
        "hub_channel",
    ]  # what plugin.json had before TASK-093
    child = await launch(argv, child_env("http://127.0.0.1:9", tmp_path), other)
    try:
        assert await asyncio.wait_for(child.proc.wait(), 60) != 0
        await asyncio.sleep(0.2)
        assert "No module named hub_channel" in "".join(child.stderr_lines)
    finally:
        await child.close()


async def test_the_session_start_hook_says_in_hook_log_when_hub_repo_is_unusable_and_never_crashes(
    tmp_path,
):
    async with live_hub(tmp_path) as hub:
        e: Env = await setup(tmp_path, hub)
        data = {"session_id": "sess-x", "source": "startup", "cwd": str(tmp_path / "other project")}
        # unset: logged, the session still gets its identity (the hook is unaffected)
        code, out, _ = await e.run("session-start", data, env=e.env())
        assert code == 0 and "agent" in out
        log = (e.dir / "hook.log").read_text()
        assert "HUB_REPO is not set" in log and "no hub tools" in log
        # set to something that is not the checkout
        await e.run("session-end", {"session_id": "sess-x"}, env=e.env())
        code, _, _ = await e.run(
            "session-start", {**data, "session_id": "sess-y"}, env=e.env(HUB_REPO=str(tmp_path))
        )
        assert code == 0 and "is not the agent-infra checkout" in (e.dir / "hook.log").read_text()
        # the real checkout: nothing logged for it
        before = (e.dir / "hook.log").read_text()
        await e.run(
            "session-start", {**data, "session_id": "sess-z"}, env=e.env(HUB_REPO=str(REPO))
        )
        added = (e.dir / "hook.log").read_text()[len(before) :]
        assert "HUB_REPO" not in added
    assert SCRIPT.is_file()
