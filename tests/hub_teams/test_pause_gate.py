"""TASK-196 (review M1): the REAL pause-gate.sh lets a paused team resume and reply, and still denies everything else."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[2] / "hub_teams" / "assets" / "pause-gate.sh"
pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the gate needs jq")


def run(pause: Path, payload: dict) -> bool:
    """True = denied."""
    out = subprocess.run(
        ["bash", str(GATE)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
            "OVERNIGHT_PAUSE_FILE": str(pause),
        },
    ).stdout
    return '"deny"' in out


def test_the_gate_self_test_passes():
    r = subprocess.run(["bash", str(GATE), "--self-test"], capture_output=True, text=True)
    assert r.returncode == 0 and "0 failed" in r.stdout, r.stdout


def test_paused_team_can_resume_and_reply_but_nothing_else(tmp_path):
    pause = tmp_path / "PAUSE"
    pause.write_text("{}")
    for name in ("resume_team", "send", "read_inbox", "wait_for_message"):
        assert not run(pause, {"tool_name": f"mcp__hub__{name}", "tool_input": {}}), name
    for name in (
        "resume_team",
        "send",
        "read_inbox",
        "wait_for_message",
    ):  # CHANNEL-PLUGIN: the plugin's own prefix
        assert not run(
            pause, {"tool_name": f"mcp__plugin_agent-hub_hub__{name}", "tool_input": {}}
        ), name
    for name in (
        "mcp__plugin_agent-hub_hub__pause_team",
        "mcp__plugin_agent-hub_hub__team_post",
        "mcp__hub__pause_team",
        "mcp__hub__team_post",
        "mcp__hub__add_pipeline_task",
        "mcp__hub__move_task",
        "mcp__other__resume_team",
        "mcp__hub__resume_team_all",
        "Bash",
        "Write",
    ):
        assert run(pause, {"tool_name": name, "tool_input": {"command": "ls"}}), name


def test_without_a_pause_file_everything_is_allowed(tmp_path):
    assert not run(tmp_path / "PAUSE", {"tool_name": "Bash", "tool_input": {"command": "ls"}})
