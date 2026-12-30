"""TWO-ACCOUNTS: the preflight, the one-command switch and the way back; the librarian and the hub's gate follow the file.
Fake folders and a fake `claude`: no account, Keychain or running agent is touched."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hub.delivery import librarian_gate
from hub_teams import accounts
from tests.scripts.test_librarian import Rig

REPO = Path(__file__).resolve().parents[2]
FAKE_CLAUDE = """#!/bin/sh
dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
if [ -f "$dir/who" ]; then printf '{"loggedIn": true, "email": "%s"}' "$(cat "$dir/who")"; else printf '{"loggedIn": false}'; fi
"""


class Box:
    def __init__(self, tmp: Path) -> None:
        self.home = tmp / "home"
        self.main, self.second = self.home / ".claude", self.home / ".claude-b"
        self.lib = self.home / ".agent-infra" / "librarian"
        self.orch = self.home / "Jarvis" / "orchestrator"
        self.file = self.home / ".agent-infra" / "claude-accounts"
        for d in (self.main, self.second, self.lib, self.orch):
            d.mkdir(parents=True)
        self.claude = tmp / "claude"
        self.claude.write_text(FAKE_CLAUDE)
        self.claude.chmod(0o755)
        (self.main / "who").write_text("first@example.com")
        trusted = {"hasTrustDialogAccepted": True, "mcpServers": {"brain": {}}}
        self.put(self.home / ".claude.json", {"projects": {str(self.lib): trusted}})

    def put(self, file: Path, data: dict) -> None:
        file.write_text(json.dumps(data))

    def ready(self) -> None:
        (self.second / "who").write_text("second@example.com")
        self.put(self.second / "settings.json", {"enabledPlugins": {"agent-hub@agent-infra": True}})
        mine = {"hasTrustDialogAccepted": True, "mcpServers": {"brain": {}}}
        self.put(self.second / ".claude.json", {"projects": {str(self.lib): mine}})

    def run(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "LIBRARIAN", "ORCH"))
        }
        env |= {
            "HOME": str(self.home),
            "CLAUDE_BIN": str(self.claude),
            "CLAUDE_ACCOUNT_NO_RESTART": "1",
        } | extra
        return subprocess.run(
            [sys.executable, str(REPO / "scripts" / "claude_account.py"), *args],
            env=env, capture_output=True, text=True, timeout=60,
        )  # fmt: skip


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def test_a_folder_that_is_not_signed_in_is_refused_and_nothing_is_written(box):
    r = box.run("use", "librarian", str(box.second))
    assert r.returncode == 1 and "is not signed in" in r.stdout
    assert not box.file.exists()


def test_what_would_leave_the_session_stuck_or_blind_is_named(box):
    (box.second / "who").write_text("second@example.com")
    out = box.run("check", "librarian", str(box.second)).stdout
    for words in ("agent-hub plugin is not on", "not trusted", "MCP server 'brain'"):
        assert words in out, out
    out = box.run("check", "jarvis-orch", str(box.second)).stdout
    assert "bypass-permissions" in out and "Chrome" in out
    assert "example.com" not in out


def test_one_command_switches_and_one_comes_back(box):
    box.ready()
    (box.lib / ".conversation-started").write_text("123\n")
    r = box.run("use", "librarian", str(box.second))
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.file.read_text() == f"librarian={box.second}\n"
    assert "would run:" in r.stdout and "librarian.sh stop" in r.stdout
    assert (box.lib / ".conversation-started").read_text() == "0\n"  # a fresh conversation
    assert "second" not in box.run("status").stdout.replace(str(box.second), "")
    assert box.run("back", "librarian").returncode == 0 and box.file.read_text() == ""


def test_the_orchestrator_moves_only_when_he_is_not_talking_to_it(box):
    r = box.run("back", "jarvis-orch")
    assert r.returncode == 1 and "--idle" in r.stdout and not box.file.exists()


def test_the_librarian_starts_in_the_folder_it_was_moved_to(tmp_path):
    rig = Rig(tmp_path)
    rig.instructions()
    second = rig.home / ".claude-b"
    second.mkdir()
    (rig.home / ".agent-infra" / "claude-accounts").write_text(f"librarian={second}\n")
    r = rig.lib("ensure")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"CLAUDE_CONFIG_DIR={second}" in rig.starts()[0]


def test_a_folder_that_is_gone_stops_the_librarian_instead_of_using_the_first_account(tmp_path):
    rig = Rig(tmp_path)
    rig.instructions()
    (rig.home / ".agent-infra" / "claude-accounts").write_text("librarian=/nowhere/at-all\n")
    r = rig.lib("ensure")
    assert r.returncode == 2 and not rig.starts()


def test_the_hubs_gate_reads_the_usage_of_the_account_the_librarian_is_on(tmp_path, monkeypatch):
    second = tmp_path / ".claude-b"
    second.mkdir()
    now = datetime.now(UTC)
    limits = {"five_hour": {"used_percentage": 1}, "seven_day": {"used_percentage": 1}}
    (second / "usage-state.json").write_text(
        json.dumps({"captured_at": int(now.timestamp()), "rate_limits": limits})
    )
    gate = librarian_gate.Gate(tmp_path / "missing.json", tmp_path / "log.json")
    assert librarian_gate.quota_block(gate, now) == "no usage data"
    file = tmp_path / "accounts"
    file.write_text(f"librarian={second}\n")
    monkeypatch.setenv("CLAUDE_ACCOUNTS_FILE", str(file))
    assert librarian_gate.quota_block(gate, now) is None
    assert accounts.folder("jarvis-orch") is None


SECRET = "Bearer not-to-be-shown"


def servers(box, **mine) -> None:
    box.put(box.home / ".claude.json", {"projects": {str(box.lib): {"mcpServers": mine}}})


def test_prepare_copies_what_is_missing_shows_names_only_and_leaves_trust_to_him(box):
    box.ready()
    brain = {"type": "http", "headers": {"Authorization": SECRET}}
    servers(box, brain=brain, other={"command": "x"})
    state = box.second / ".claude.json"
    box.put(state, {"keep": 1, "projects": {str(box.lib): {"mcpServers": {"other": {"own": 1}}}}})
    was = state.read_bytes()
    r = box.run("prepare", "librarian", str(box.second))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "copied: brain" in r.stdout and SECRET not in r.stdout + r.stderr
    now = json.loads(state.read_text())
    assert now["keep"] == 1
    assert now["projects"][str(box.lib)] == {"mcpServers": {"other": {"own": 1}, "brain": brain}}
    assert "STILL TO DO: the folder is not trusted" in r.stdout
    (backup,) = box.second.glob(".claude.json.before-prepare-*")
    assert backup.read_bytes() == was
    assert state.stat().st_mode & 0o777 == backup.stat().st_mode & 0o777 == 0o600
    assert not list(box.second.glob("*.tmp"))
    again = box.run("prepare", "librarian", str(box.second))
    assert "nothing to copy" in again.stdout
    assert len(list(box.second.glob(".claude.json.before-prepare-*"))) == 1


def test_prepare_list_names_and_writes_nothing(box):
    box.ready()
    servers(box, extra={"headers": {"a": SECRET}})
    box.put(box.second / ".claude.json", {"claudeAiMcpEverConnected": ["claude.ai New"]})
    box.put(
        box.home / ".claude.json",
        {
            "claudeAiMcpEverConnected": ["claude.ai Old"],
            "projects": {str(box.orch): {"mcpServers": {"extra": {"headers": {"a": SECRET}}}}},
        },
    )
    was = (box.second / ".claude.json").read_bytes()
    r = box.run("prepare", "jarvis-orch", str(box.second), "--list")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "would copy: extra" in r.stdout and SECRET not in r.stdout
    assert "only the second account has had: claude.ai New" in r.stdout
    assert "it would be without: claude.ai Old" in r.stdout
    assert "bypass-permissions" in r.stdout
    assert (box.second / ".claude.json").read_bytes() == was
    assert not list(box.second.glob(".claude.json.*"))


def test_prepare_does_not_write_over_a_file_it_cannot_read(box):
    box.ready()
    (box.second / ".claude.json").write_text("{half")
    r = box.run("prepare", "librarian", str(box.second))
    assert r.returncode == 1 and "not valid JSON" in r.stdout
    assert (box.second / ".claude.json").read_text() == "{half"


def test_a_file_that_changed_meanwhile_is_not_replaced(tmp_path):
    spec = importlib.util.spec_from_file_location("ca", REPO / "scripts" / "claude_account.py")
    assert spec and spec.loader
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    state = tmp_path / ".claude.json"
    state.write_text('{"theirs": 2}')
    with pytest.raises(tool.Refused, match="changed while this ran"):
        tool.swap(state, b'{"theirs": 1}', {"ours": 1})
    assert state.read_text() == '{"theirs": 2}'
    assert list(tmp_path.iterdir()) == [state]
