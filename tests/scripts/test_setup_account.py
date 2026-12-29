"""scripts/setup-account.sh in a temp HOME with a fake claude: the second account gets its own folder, the first is only read, nothing
he must consent to himself is carried over, and only Apple's Terminal is pointed at it."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FAKE = """#!/bin/sh
echo "$CLAUDE_CONFIG_DIR|$*" >> "$LOG"
case "$1 $2" in
  "plugin list") cat "$CLAUDE_CONFIG_DIR/fake-plugins" 2>/dev/null ;;
  "plugin install") [ "$3" = "$BROKEN" ] && exit 1; echo "$3" >> "$CLAUDE_CONFIG_DIR/fake-plugins" ;;
  "mcp get") exit 1 ;;
esac
exit 0
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h, main = tmp_path / "home", tmp_path / "home" / ".claude"
    (main / "skills" / "mine").mkdir(parents=True)
    (main / "skills" / "synced").mkdir()
    (main / "statusline-with-usage.sh").write_text("cat > ~/.claude/statusline-sessions/x\n")
    settings = {
        "theme": "t",
        "statusLine": {"type": "command", "command": "bash ~/.claude/statusline-with-usage.sh"},
        "skipDangerousModePermissionPrompt": True,
        "permissions": {"allow": ["Bash(ls)"], "deny": ["mcp__own"]},
        "enabledPlugins": {"agent-hub@agent-infra": True, "other@m": True, "off@m": False},
    }
    (main / "settings.json").write_text(json.dumps(settings))
    (h / ".zshrc").write_text("alias a=b\n")
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(FAKE)
    fake.chmod(0o755)
    return h


def run(home: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "HUB_REPO")}
    path = f"{home.parent / 'bin'}:{os.environ['PATH']}"
    e = {**base, "HOME": str(home), "PATH": path, "LOG": str(home.parent / "log"), "BROKEN": "", **env}  # fmt: skip
    cmd = ["bash", str(ROOT / "scripts" / "setup-account.sh"), *args]
    return subprocess.run(cmd, env=e, capture_output=True, text=True, timeout=60)


def test_the_second_account_is_set_up_and_the_first_is_untouched(home: Path):
    before = (home / ".claude" / "settings.json").read_text()
    r = run(home, "--terminal")
    assert r.returncode == 0, r.stdout + r.stderr
    b = home / ".claude-b"
    got = json.loads((b / "settings.json").read_text())
    assert (
        got["theme"] == "t" and got["statusLine"]["command"] == f"bash {b}/statusline-with-usage.sh"
    )
    assert "skipDangerousModePermissionPrompt" not in got and "allow" not in got["permissions"]
    assert {"mcp__own", "mcp__claude_ai_Agent_Hub__*"} <= set(got["permissions"]["deny"])
    assert (
        str(b) in (b / "statusline-with-usage.sh").read_text()
    )  # its usage never lands in the first account's files
    assert (b / "skills" / "mine").is_symlink() and not (b / "skills" / "synced").exists()
    assert (b / "fake-plugins").read_text().split() == ["agent-hub@agent-infra", "other@m"]
    assert b.stat().st_mode & 0o777 == 0o700
    assert (home / ".claude" / "settings.json").read_text() == before
    calls = (home.parent / "log").read_text().splitlines()
    assert calls and all(
        c.startswith(f"{b}|") for c in calls
    )  # never a command on the first account


def test_a_second_run_changes_nothing(home: Path):
    run(home, "--terminal")
    state = [
        (home / p).read_text()
        for p in (".zshrc", ".claude-b/settings.json", ".claude-b/fake-plugins")
    ]
    assert run(home, "--terminal").returncode == 0
    assert state == [
        (home / p).read_text()
        for p in (".zshrc", ".claude-b/settings.json", ".claude-b/fake-plugins")
    ]


@pytest.mark.parametrize(
    ("app", "tmux", "second"),
    [("Apple_Terminal", "", True), ("ghostty", "", False), ("Apple_Terminal", "x", False)],
)
def test_only_the_terminal_app_uses_it(home: Path, app: str, tmux: str, second: bool):
    run(home, "--terminal")
    r = subprocess.run(
        ["/bin/zsh", "-fc", f'source {home}/.zshrc; printf "%s" "${{CLAUDE_CONFIG_DIR:-first}}"'],
        env={"HOME": str(home), "TERM_PROGRAM": app, "TMUX": tmux}, capture_output=True, text=True, timeout=20,
    )  # fmt: skip
    assert r.stdout == (str(home / ".claude-b") if second else "first"), r.stderr


def test_refusals(home: Path):
    assert run(home, "--dir", str(home / ".claude")).returncode == 2
    assert run(home, "--dir", "/tmp/a;b").returncode == 2
    r = run(home, BROKEN="agent-hub@agent-infra")
    assert r.returncode == 1 and "would not be on the hub" in r.stderr
    dry = run(home, "--dry-run", "--dir", str(home / ".claude-c"))
    assert dry.returncode == 0 and not (home / ".claude-c").exists()
