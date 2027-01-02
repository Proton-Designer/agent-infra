"""The helper starts with the checkout's own .venv and no `uv` stays above it (a `uv` that lives as long as a session holds the
lock of uv's cache, which then can never be pruned). Where that .venv cannot import it, `uv run` as before."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from hub_channel import standdown
from hub_teams import launcher
from tests.claude_code.test_hooks import PLUGIN
from tests.claude_code.test_plugin_mcp import REPO, child_env, launch
from tests.hub_channel.test_live import live_hub


def member_server(repo: Path | str, url: str = "http://127.0.0.1:8700") -> dict:
    return launcher.render_mcp(url, Path(repo))["mcpServers"]["hub"]


def fake(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def start(tmp_path: Path, repo: Path) -> tuple[list[str], int]:
    """The member's start line, run with a stand-in `uv` on PATH: (what the stand-ins saw, the pid that was started)."""
    said = tmp_path / "said"
    fake(tmp_path / "bin" / "uv", f'echo "uv $$ $*" >> "{said}"')
    server = member_server(repo)
    env = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}
    proc = subprocess.Popen([server["command"], *server["args"]], env=env, cwd=tmp_path)
    assert proc.wait(timeout=30) == 0
    return said.read_text().splitlines(), proc.pid


def a_repo(tmp_path: Path, imports: bool) -> Path:
    repo = tmp_path / "a repo"  # the deploy folder has a space in its path
    said = tmp_path / "said"
    check = "exit 0" if imports else "exit 1"
    fake(
        repo / ".venv" / "bin" / "python",
        f'if [ "$2" = -c ]; then {check}; fi\necho "python $$ $PYTHONPATH $*" >> "{said}"',
    )
    return repo


def test_a_sound_venv_is_the_helper_itself_with_no_uv_above(tmp_path):
    repo = a_repo(tmp_path, imports=True)
    said, pid = start(tmp_path, repo)
    assert said == [f"python {pid} {repo} -P -m hub_channel"]  # same process: exec, no parent left


@pytest.mark.parametrize("broken", ["no venv", "python gone", "cannot import"])
def test_without_a_usable_venv_uv_starts_it_as_before(tmp_path, broken):
    repo = a_repo(tmp_path, imports=broken != "cannot import")
    python = repo / ".venv" / "bin" / "python"
    if broken == "no venv":
        python.unlink()
    elif broken == "python gone":
        python.unlink()
        python.symlink_to(tmp_path / "an interpreter that was removed")
    said, pid = start(tmp_path, repo)
    assert said == [f"uv {pid} run --directory {repo} python -m hub_channel"]


@pytest.mark.guard
def test_the_plugin_starts_it_by_the_same_line():
    plugin = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    server = plugin["mcpServers"]["hub"]
    member = member_server("${HUB_REPO}")
    assert (server["command"], server["args"]) == (member["command"], member["args"])
    assert (
        "${" not in launcher.CHANNEL_START
    )  # Claude Code would expand it before the shell sees it


def test_the_plugin_copy_still_stands_down_beside_a_member_s_own_server():
    server = member_server(REPO)
    env = {"HUB_URL": "http://127.0.0.1:8700", "HUB_TOKEN": "x"}
    assert standdown.covers(server | {"env": server["env"] | {"HUB_TOKEN": "x"}}, env)
    gone = member_server("/nowhere/at/all")
    assert not standdown.covers(gone | {"env": gone["env"] | {"HUB_TOKEN": "x"}}, env)


async def test_a_member_s_own_server_starts_for_real_from_any_folder_and_without_uv(tmp_path):
    folder = tmp_path / "team home"
    folder.mkdir()
    (folder / "json.py").write_text("raise SystemExit('the session folder was imported from')\n")
    async with live_hub(tmp_path) as hub:
        server = member_server(REPO, hub.url)
        env = child_env(hub.url, tmp_path / "sessions")
        env |= server["env"] | {"HUB_TOKEN": await hub.agent("alice")}
        child = await launch([server["command"], *server["args"]], env, folder)
        try:
            await child.handshake()
            names = {t["name"] for t in (await child.request("tools/list"))["result"]["tools"]}
            assert {"send", "read_inbox", "whoami"} <= names
            ps = ["ps", "-ww", "-o", "command=", "-p", str(child.proc.pid)]
            command = (
                await asyncio.to_thread(
                    subprocess.run, ps, capture_output=True, text=True, check=True
                )
            ).stdout
            assert command.rstrip().endswith("-P -m hub_channel") and "uv run" not in command
            assert os.sep + ".venv" + os.sep in command or "Python.app" in command
        finally:
            await child.close()
