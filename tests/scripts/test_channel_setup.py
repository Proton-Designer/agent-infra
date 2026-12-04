# ruff: noqa: F811
"""CHANNEL-PLUGIN: the machine side of the plugin channel: setup-macbook.sh checks the managed settings file and prints the one sudo
command (never runs sudo), the installer merges and keeps what is there, scripts/claude-hub starts a channel session only when the file
allows it."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from tests.scripts.test_setup_macbook import LAUNCHER, NODE, rig  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "integrations" / "claude-code" / "install-managed-settings.sh"
WRAPPER = ROOT / "scripts" / "claude-hub"
GOOD = {
    "channelsEnabled": True,
    "allowedChannelPlugins": [{"marketplace": "agent-infra", "plugin": "agent-hub"}],
}


def test_setup_prints_the_one_sudo_command_when_the_managed_file_is_missing(rig, tmp_path):
    r = rig.run("--dry-run", MANAGED_SETTINGS=str(tmp_path / "none.json"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "NEEDS YOU: the agent-hub channel is not allowed on this Mac" in r.stdout
    assert f"sudo bash {ROOT}/integrations/claude-code/install-managed-settings.sh" in r.stdout
    assert not (
        rig.bin / "sudo"
    ).exists()  # a fake sudo would not even be found: the script only prints the line


def test_setup_is_quiet_about_it_when_the_file_is_right(rig, tmp_path):
    f = tmp_path / "managed.json"
    f.write_text(json.dumps(GOOD))
    r = rig.run("--dry-run", MANAGED_SETTINGS=str(f))
    assert (
        "ok      managed settings allow the agent-hub channel" in r.stdout
        and "NEEDS YOU" not in r.stdout
    )


def test_the_installer_merges_keeps_other_settings_and_is_idempotent(tmp_path):
    f = tmp_path / "managed.json"
    f.write_text(
        json.dumps({"allowedChannelPlugins": [{"marketplace": "x", "plugin": "y"}], "other": 1})
    )
    for _ in range(2):
        subprocess.run(
            ["bash", str(INSTALL)],
            env={**os.environ, "MANAGED_SETTINGS": str(f)},
            check=True,
            capture_output=True,
        )
    got = json.loads(f.read_text())
    assert got["other"] == 1 and got["channelsEnabled"] is True
    assert got["allowedChannelPlugins"] == [
        {"marketplace": "x", "plugin": "y"},
        GOOD["allowedChannelPlugins"][0],
    ]


def run_wrapper(tmp_path: Path, managed: Path) -> str:
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    c = fake / "claude"
    c.write_text('#!/bin/sh\necho "push=$HUB_CHANNEL_PUSH args=$*"\n')
    c.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "MANAGED_SETTINGS": str(managed)}
    return subprocess.run(
        ["bash", str(WRAPPER), "--model", "sonnet"], env=env, capture_output=True, text=True
    ).stdout


def test_claude_hub_is_a_channel_session_only_when_the_file_allows_it(tmp_path):
    f = tmp_path / "managed.json"
    assert (
        run_wrapper(tmp_path, f).strip() == "push= args=--model sonnet"
    )  # no file: a plain session, no push
    f.write_text(json.dumps(GOOD))
    assert (
        run_wrapper(tmp_path, f).strip()
        == "push=1 args=--channels plugin:agent-hub@agent-infra --model sonnet"
    )


def test_the_installer_never_flips_an_explicit_channels_off(tmp_path):
    f = tmp_path / "managed.json"
    f.write_text(json.dumps({"channelsEnabled": False, "other": 1}))
    r = subprocess.run(
        ["bash", str(INSTALL)],
        env={**os.environ, "MANAGED_SETTINGS": str(f)},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 2 and "explicitly false" in r.stdout
    assert json.loads(f.read_text()) == {"channelsEnabled": False, "other": 1}  # untouched
