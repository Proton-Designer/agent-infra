"""The team-supervisor installer renders a valid plist and refuses to load without the provisioner token."""

import os
import subprocess
from pathlib import Path

from tests.launchd_lib import plist_is_valid

SH = Path(__file__).resolve().parents[2] / "integrations" / "launchd" / "install-team-supervisor.sh"


def run(tmp_path, *args, security="/usr/bin/false"):
    # where the installer looks after the login shell: a machine without zsh, or without Claude Code, has them here
    for name in ("uv", "tmux", "claude"):
        exe = tmp_path / ".local" / "bin" / name
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    env = {
        **os.environ,
        "LAUNCH_AGENTS_DIR": str(tmp_path / "LA"),
        "SECURITY": security,
        "LAUNCHCTL": "/usr/bin/true",
        "HOME": str(tmp_path),
    }
    return subprocess.run(["bash", str(SH), *args], capture_output=True, text=True, env=env)


def test_renders_but_does_not_load_without_a_provisioner_token(tmp_path):
    r = run(tmp_path, "mini")
    assert r.returncode == 0, r.stderr
    plist = tmp_path / "LA" / "com.agent-infra.team-supervisor.plist"
    text = plist.read_text()
    assert (
        "__" not in text
        and "hub_teams" in text
        and "<string>supervise</string>" in text
        and "HUB_MACHINE" in text
    )
    assert plist_is_valid(plist)
    assert "NOT loading the supervisor" in r.stdout and "agent-hub-team" in r.stdout
    assert "ahk_" not in text  # no secret in the plist


def test_rejects_bad_machine_and_url_and_uninstalls(tmp_path):
    assert run(tmp_path, "Bad Machine").returncode == 1
    assert run(tmp_path, "mini", "http://x; rm -rf /").returncode == 1
    run(tmp_path, "mini")
    r = run(tmp_path, "--uninstall")
    assert (
        r.returncode == 0
        and not (tmp_path / "LA" / "com.agent-infra.team-supervisor.plist").exists()
    )
