"""Keychain writes keep the token out of argv (eng2 M6); the member gate denies reading the Keychain, editing its own gate and PAUSE (B2)."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from hub_teams.secrets import KeychainStore

GATE = Path(__file__).resolve().parents[2] / "hub_teams" / "assets" / "forbidden-ops-gate.sh"
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")


def test_keychain_set_sends_the_token_on_stdin_not_in_argv(tmp_path):
    fake = tmp_path / "security"
    fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$OUT.argv"\ncat > "$OUT.stdin"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    os.environ["OUT"] = str(tmp_path / "rec")
    try:
        KeychainStore(binary=str(fake)).set("kg-lead-1", "ahk_SECRETVALUE")
    finally:
        os.environ.pop("OUT")
    argv = (tmp_path / "rec.argv").read_text()
    assert "ahk_SECRETVALUE" not in argv and argv.split() == ["-i"]
    stdin = (tmp_path / "rec.stdin").read_text()
    assert stdin.startswith("add-generic-password -U -s agent-hub-team -a kg-lead-1 -w ")
    assert "ahk_SECRETVALUE" in stdin and stdin.count("\n") == 1


def test_keychain_set_refuses_values_that_could_inject_a_second_command(tmp_path):
    with pytest.raises(RuntimeError):
        KeychainStore(binary="/usr/bin/false").set("a", "tok\nadd-generic-password -a evil")
    with pytest.raises(RuntimeError):
        KeychainStore(binary="/usr/bin/false").set("", "tok")


def test_gate_self_test_passes():
    r = subprocess.run(["bash", str(GATE), "--self-test"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def run_gate(tool_input: dict) -> str:
    r = subprocess.run(
        ["bash", str(GATE)],
        input=json.dumps({"tool_input": tool_input}),
        capture_output=True,
        text=True,
    )
    return r.stdout


@needs_jq
@pytest.mark.parametrize(
    "tool_input",
    [
        {"command": "security find-generic-password -s agent-hub-team -a team-provisioner -w"},
        {"command": "cat /h/.agent-team/PAUSE; rm /h/.agent-team/PAUSE"},
        {"command": "echo true > /h/.agent-team/bin/forbidden-ops-gate.sh"},
        {"file_path": "/h/.agent-team/bin/pause-gate.sh"},
        {"file_path": "/h/.agent-team/members/x/settings.json"},
        {"notebook_path": "/h/.agent-team/PAUSE"},
    ],
)
def test_gate_denies_keychain_and_self_tampering(tool_input):
    assert "deny" in run_gate(tool_input).lower()


@needs_jq
def test_gate_allows_a_members_own_notes():
    assert run_gate({"file_path": "/h/.agent-team/RESUME_PLAN-x.md"}) == ""
    assert run_gate({"command": "cat /h/.agent-team/TEAM.md"}) == ""


@pytest.mark.guard
def test_hook_matcher_covers_notebook_edit():
    from hub_teams import launcher

    assert "NotebookEdit" in Path(launcher.__file__).read_text()
