"""build.sh and install-messages-reader.sh: the program is built once and not overwritten unasked, launchd starts it and nothing
else, and no deploy script touches it. A made-up home folder, a fake codesign and launchctl."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

import pytest

from tests.launchd_lib import plist_is_valid
from tests.sources.reader import compiler

ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / "integrations" / "messages-reader" / "build.sh"
INSTALL = ROOT / "integrations" / "launchd" / "install-messages-reader.sh"
LABEL = "com.agent-infra.messages-reader"
FAKE_LAUNCHCTL = """#!/bin/sh
echo "$@" >> "$FAKE_LOG"
case "$1" in
  bootstrap) touch "$FAKE_LOG.loaded" ;;
  bootout) rm -f "$FAKE_LOG.loaded" ;;
  print) [ -e "$FAKE_LOG.loaded" ] || exit 1; echo "state = running" ;;
esac
"""


def script(path: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(path), *args], capture_output=True, text=True, timeout=180, env=env
    )


def executable(path: Path, text: str) -> str:
    path.write_text(text)
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "a home"
    home.mkdir()
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "FAKE_LOG": str(tmp_path / "calls"),
        "CODESIGN": executable(tmp_path / "codesign", '#!/bin/sh\necho "codesign $@" >> "$FAKE_LOG"\n'),
        "CLANG": compiler() or "",
        "LAUNCHCTL": executable(tmp_path / "launchctl", FAKE_LAUNCHCTL),
        "LAUNCHD_POLL_S": "0",
    }  # fmt: skip


def support(env: dict[str, str]) -> Path:
    return Path(env["HOME"]) / "Library" / "Application Support" / "agent-infra"


def test_build_once_and_replace_only_when_asked(env):
    if not env["CLANG"]:
        pytest.skip("no C compiler on this machine: the Messages reader cannot be built")
    binary = support(env) / "bin" / "messages-reader"
    made = script(BUILD, env=env)
    assert made.returncode == 0, made.stderr
    assert f"installed {binary} (version 2)" in made.stdout
    calls = Path(env["FAKE_LOG"]).read_text()
    assert "--sign - --identifier com.agent-infra.messages-reader --options runtime" in calls
    first = binary.stat().st_ino
    again = script(BUILD, env=env)
    assert again.returncode == 1 and "loses Full Disk Access" in again.stderr
    assert binary.stat().st_ino == first
    assert script(BUILD, "--force", env=env).returncode == 2
    assert script(BUILD, "--replace", env=env).returncode == 0
    assert binary.stat().st_ino != first and sorted(p.name for p in binary.parent.iterdir()) == [
        "messages-reader"
    ]


def test_a_build_that_fails_leaves_what_was_there(env, tmp_path):
    binary = support(env) / "bin" / "messages-reader"
    binary.parent.mkdir(parents=True)
    executable(binary, "#!/bin/sh\necho 1\n")
    env["CLANG"] = executable(tmp_path / "clang", "#!/bin/sh\nexit 1\n")
    assert script(BUILD, "--replace", env=env).returncode != 0
    assert binary.read_text() == "#!/bin/sh\necho 1\n"
    assert [p.name for p in binary.parent.iterdir()] == ["messages-reader"]


def test_printing_changes_nothing(env):
    said = script(INSTALL, env=env)
    assert said.returncode == 0 and "nothing was changed" in said.stdout
    assert list(Path(env["HOME"]).iterdir()) == [] and not Path(env["FAKE_LOG"]).exists()


def test_install_and_remove(env):
    agents = Path(env["HOME"]) / "Library" / "LaunchAgents"
    early = script(INSTALL, "--load", env=env)
    assert early.returncode == 1 and "build.sh first" in early.stderr
    assert list(Path(env["HOME"]).iterdir()) == []
    binary = support(env) / "bin" / "messages-reader"
    binary.parent.mkdir(parents=True)
    executable(binary, "#!/bin/sh\necho 1\n")
    done = script(INSTALL, "--load", env=env)
    assert done.returncode == 0, done.stderr
    folder = support(env) / "messages-reader"
    assert folder.stat().st_mode & 0o777 == 0o700
    path = agents / f"{LABEL}.plist"
    assert plist_is_valid(path)
    plist = plistlib.loads(path.read_bytes())
    # launchd starts the program itself: no shell, no uv, nothing from the environment
    assert plist["ProgramArguments"] == [str(binary)]
    assert plist["Label"] == LABEL and plist["RunAtLoad"] is True and plist["KeepAlive"] is True
    assert plist["ThrottleInterval"] >= 10 and "EnvironmentVariables" not in plist
    (folder / "allowed").write_text("")
    assert script(INSTALL, "--uninstall", env=env).returncode == 0
    assert not path.exists() and not (folder / "allowed").exists() and binary.exists()


def test_uninstall_stops_when_the_program_stays(env):
    agents = Path(env["HOME"]) / "Library" / "LaunchAgents"
    binary = support(env) / "bin" / "messages-reader"
    binary.parent.mkdir(parents=True)
    executable(binary, "#!/bin/sh\necho 1\n")
    assert script(INSTALL, "--load", env=env).returncode == 0
    stubborn = FAKE_LAUNCHCTL.replace('rm -f "$FAKE_LOG.loaded"', "exit 5")
    executable(Path(env["LAUNCHCTL"]), stubborn)
    r = script(INSTALL, "--uninstall", env=env | {"LAUNCHD_GONE_S": "0", "LAUNCHD_POLL_S": "0.1"})
    assert r.returncode == 1 and "still loaded" in r.stderr and "removed" not in r.stdout
    assert (agents / f"{LABEL}.plist").exists()


def test_no_deploy_script_builds_or_installs_it():
    own = {BUILD, INSTALL}
    named = [
        str(p.relative_to(ROOT))
        for top in ("scripts", "integrations", "ops")
        for p in (ROOT / top).rglob("*.sh")
        if p not in own and ("messages-reader" in p.read_text())
    ]
    assert named == []
