"""integrations/launchd/install-hub-node.sh + resolve-bin.sh + setup-macbook.sh step 5 (TASK-067): the node's LaunchAgent PATH
is minimal, so the installer must write the absolute paths of claude/tmux/uv. Fakes only (HOME in tmp, fake launchctl)."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

import pytest

from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "integrations" / "launchd" / "install-hub-node.sh"
SETUP = ROOT / "scripts" / "setup-macbook.sh"


def fake(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.home = tmp / "home"
        self.home.mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.log = tmp / "log"
        self.lcstate = tmp / "lcstate"
        fake_launchctl.install(self.bin / "launchctl", self.lcstate, self.log)
        self.local = self.home / ".local" / "bin"  # where the official installer puts claude
        self.dest = self.home / "Library" / "LaunchAgents" / "com.agent-infra.hub-node.plist"

    def env(self, **kw: str) -> dict[str, str]:
        e = {
            **os.environ, "HOME": str(self.home), "LAUNCHCTL": str(self.bin / "launchctl"),
            "RESOLVE_DIRS": str(self.local),  # no real /opt/homebrew etc. can leak in
            "PATH": f"{self.bin}:/usr/bin:/bin", **kw,
        }  # fmt: skip
        # nor the system's own folders into the login shell: Linux has a real tmux in /usr/bin
        ours = [d for d in e["PATH"].split(":") if d not in ("/usr/bin", "/bin")]
        e.setdefault("RESOLVER_SHELL", f"/usr/bin/env PATH={':'.join(ours)} /bin/sh -c")
        for k in ("CLAUDE_BIN", "TMUX_BIN", "UV_BIN"):
            e.pop(k, None) if k not in kw else None
        return e

    def install(self, *args: str, **kw: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(INSTALL), *(args or ("mini",))],
            env=self.env(**kw),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def plist(self) -> dict:
        return plistlib.loads(self.dest.read_bytes())


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    fake(r.local / "uv")
    fake(r.local / "tmux")
    return r


def test_claude_in_local_bin_is_written_into_the_plist_with_a_path_that_can_find_it(rig):
    claude = fake(
        rig.local / "claude"
    )  # NOT on the plist's old PATH (/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin)
    r = rig.install()
    assert r.returncode == 0, r.stdout + r.stderr
    env = rig.plist()["EnvironmentVariables"]
    assert env["HUB_NODE_CLAUDE"] == str(claude) and env["HUB_NODE_TMUX"] == str(rig.local / "tmux")
    assert env["HUB_NODE_UV"] == str(rig.local / "uv")
    assert env["PATH"].split(":")[0] == str(rig.local) and "/usr/bin" in env["PATH"].split(":")
    assert (
        env["HUB_REPO"] == str(ROOT)
        and env["HUB_MACHINE"] == "mini"
        and env["HUB_NODE_MACHINE"] == "mini"
    )
    assert "bootstrap" in rig.log.read_text() and "ahk_" not in rig.dest.read_text()


def test_claude_found_by_the_login_shell_wins_and_an_override_beats_it(rig, tmp_path):
    elsewhere = fake(tmp_path / "opt" / "claude")
    r = rig.install(
        PATH=f"{rig.bin}:{elsewhere.parent}:/usr/bin:/bin"
    )  # `sh -c 'command -v claude'` finds it
    assert r.returncode == 0, r.stderr
    env = rig.plist()["EnvironmentVariables"]
    assert env["HUB_NODE_CLAUDE"] == str(elsewhere) and str(elsewhere.parent) in env["PATH"].split(
        ":"
    )  # its dir is on the PATH
    mine = fake(tmp_path / "mine" / "claude")
    assert rig.install(CLAUDE_BIN=str(mine)).returncode == 0
    assert rig.plist()["EnvironmentVariables"]["HUB_NODE_CLAUDE"] == str(mine)


def test_no_claude_is_a_clear_refusal_and_nothing_is_installed(rig):
    r = rig.install()
    assert r.returncode == 1 and "claude not found" in r.stderr and "CLAUDE_BIN" in r.stderr
    assert not rig.dest.exists() and not rig.log.exists()  # no plist, no launchctl call


def test_missing_tmux_only_warns_and_leaves_the_path_empty(rig):
    fake(rig.local / "claude")
    (rig.local / "tmux").unlink()
    r = rig.install()
    assert r.returncode == 0 and "tmux not found" in r.stderr
    assert rig.plist()["EnvironmentVariables"]["HUB_NODE_TMUX"] == ""


def test_a_path_with_odd_characters_is_refused(rig, tmp_path):
    odd = fake(tmp_path / "we ird|dir" / "claude")
    r = rig.install(CLAUDE_BIN=str(odd))
    assert r.returncode == 1 and not rig.dest.exists()


def test_uninstall_still_works_without_any_binaries(rig):
    r = rig.install("--uninstall")
    assert r.returncode == 0 and "removed" in r.stdout


# ------------------------------------------------------------------ setup-macbook.sh step 5
def test_setup_macbook_checks_claude_before_installing_the_node(rig, tmp_path):
    e = rig.env(HUB_MACHINE="macbook", ZSHENV_FILE=str(tmp_path / "zshenv"))
    # step 5 only: the earlier steps need Tailscale, so source the one block under test
    block = SETUP.read_text().split("# 5. hub-node LaunchAgent")[1].split("# 6. brain-mcp")[0]
    script = f'set -euo pipefail\nREPO="{ROOT}"; MACHINE=macbook; HUB_URL=https://x:8443; DRY=1; SKIP_NODE=0\nsay() {{ echo "==> $*"; }}\nhave_key() {{ return 0; }}\n{block}'
    r = subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "claude not found" in r.stderr  # fails early, before any install
    fake(rig.local / "claude")
    r = subprocess.run(["bash", "-c", script], env=e, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "claude ->" in r.stdout and "[dry-run] would run" in r.stdout
    assert not rig.dest.exists()
