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
        "env": {"ANTHROPIC_API_KEY": "x"},
        "hooks": {"Stop": []},
        "permissions": {
            "allow": ["Bash(ls)"],
            "deny": ["mcp__own"],
            "defaultMode": "bypassPermissions",
        },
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
    assert not {"skipDangerousModePermissionPrompt", "env", "hooks"} & set(got)
    assert list(got["permissions"]) == ["deny"]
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


def shell(home: Path, line: str, app: str, **env: str) -> str:
    e = {"HOME": str(home), "TERM_PROGRAM": app, "PATH": f"{home.parent / 'bin'}:/usr/bin:/bin", "LOG": str(home.parent / "log2"), **env}  # fmt: skip
    cmd = ["/bin/zsh", "-fc", f"source {home}/.zshrc; {line}"]
    r = subprocess.run(cmd, env=e, capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.mark.parametrize(
    ("app", "env", "account"),
    [
        ("Apple_Terminal", {}, ".claude-b"),
        ("ghostty", {}, ""),
        ("Apple_Terminal", {"TMUX": "x"}, ""),
        ("Apple_Terminal", {"CLAUDE_CONFIG_DIR": "/by/hand"}, "/by/hand"),
    ],
)
def test_only_claude_in_the_terminal_app_uses_it(home: Path, app: str, env: dict, account: str):
    run(home, "--terminal")
    shell(home, "claude hello", app, **env)
    used = (home.parent / "log2").read_text().split("|")[0]
    assert used == (str(home / account) if account == ".claude-b" else account)


def test_nothing_started_from_the_terminal_app_inherits_the_account(home: Path):
    """A tmux server first started there would put every agent in it on the second account."""
    run(home, "--terminal")
    assert "CLAUDE_CONFIG_DIR" not in shell(home, "/usr/bin/env", "Apple_Terminal")


def test_an_older_block_is_replaced_and_the_rest_of_the_file_kept(home: Path):
    rc = home / ".zshrc"
    rc.write_text("alias a=b\n\n# >>> agent-infra second account (old)\nexport CLAUDE_CONFIG_DIR=/x\n# <<< agent-infra second account\nalias c=d\n")  # fmt: skip
    run(home, "--terminal")
    text = rc.read_text()
    assert "export CLAUDE_CONFIG_DIR" not in text and "alias a=b" in text and "alias c=d" in text
    assert text.count("# >>> agent-infra second account") == 1
    rc.write_text("# >>> agent-infra second account (cut off)\nalias keep=me\n")
    assert run(home, "--terminal").returncode == 1 and "keep=me" in rc.read_text()


@pytest.mark.parametrize("spelled", ["{h}/.claude", "{h}/.claude//", "{h}/./.claude", "{h}/x/../.claude", "{h}/missing/../.claude", "{h}/missing/..", "{h}/link", "{h}/.claude/b"])  # fmt: skip
def test_the_first_accounts_folder_is_refused_however_it_is_spelled(home: Path, spelled: str):
    (home / "x").mkdir()
    (home / "link").symlink_to(home / ".claude")
    line = home / ".claude" / "statusline-with-usage.sh"
    before = line.read_text()
    r = run(home, "--dir", spelled.format(h=home))
    assert r.returncode == 2 and line.read_text() == before and not (home.parent / "log").exists()


def test_refusals(home: Path):
    assert run(home, "--dir", "/tmp/a;b").returncode == 2
    r = run(home, BROKEN="agent-hub@agent-infra")
    assert r.returncode == 1 and "would not be on the hub" in r.stderr
    dry = run(home, "--dry-run", "--dir", str(home / ".claude-c"))
    assert dry.returncode == 0 and not (home / ".claude-c").exists()
