"""The drill's own deploy runs the real prod.sh, with the live labels written into it: the `launchctl` it finds must only ever
reach the copy's jobs."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.breakit import deploy_tools, guard


@pytest.fixture
def shim(tmp_path: Path):
    """The shim with an `echo` where the real launchctl is."""
    root = tmp_path / "copy"
    (root / "state").mkdir(parents=True)
    (root / "jobs").mkdir()
    said = tmp_path / "said"
    real = tmp_path / "launchctl.real"
    real.write_text(f'#!/bin/sh\necho "$@" >> "{said}"\n')
    real.chmod(0o755)
    text = deploy_tools.LAUNCHCTL.format(
        python=sys.executable, root=str(root), prefix=guard.LABEL_PREFIX
    )
    assert '"/bin/launchctl"' in text
    path = tmp_path / "launchctl"
    path.write_text(text.replace('"/bin/launchctl"', repr(str(real))))
    path.chmod(0o755)

    def run(*args: str) -> tuple[int, str]:
        done = subprocess.run(
            [str(path), *args],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "DRILL_PGRP": "0"},
        )
        got = said.read_text() if said.exists() else ""
        said.unlink(missing_ok=True)
        return done.returncode, got.strip()

    return root, run


def test_a_live_label_becomes_the_copys(shim):
    _, run = shim
    domain = f"gui/{os.getuid()}"
    for verb in ("print", "bootout"):
        assert run(verb, f"{domain}/com.agent-infra.hub") == (
            0,
            f"{verb} {domain}/com.agent-infra-drill.hub",
        )


@pytest.mark.parametrize(
    "args",
    [
        ("print", "gui/{uid}/com.apple.Finder"),
        ("bootout", "gui/{uid}/com.other.hub"),
        ("bootout", "system/com.agent-infra.hub"),
        ("bootout", "gui/{uid}"),
        ("kickstart", "-k", "gui/{uid}/com.apple.Finder"),
        ("kickstart", "-p", "gui/{uid}/com.agent-infra.hub"),
        ("kill", "KILL", "gui/{uid}/com.agent-infra.hub"),
        ("remove", "com.agent-infra.hub"),
        ("unload", "/tmp/x.plist"),
    ],
)
def test_anything_else_is_refused_before_launchctl(shim, args):
    _, run = shim
    assert run(*(a.format(uid=os.getuid()) for a in args)) == (64, "")


def test_a_plist_is_loaded_only_as_a_copy_with_the_drills_label(shim, tmp_path):
    root, run = shim
    domain = f"gui/{os.getuid()}"
    mine = root / "com.agent-infra.hub.plist"
    mine.write_bytes(plistlib.dumps({"Label": "com.agent-infra.hub", "ProgramArguments": ["x"]}))
    out = root / "jobs" / "com.agent-infra-drill.hub.plist"
    assert run("bootstrap", domain, str(mine)) == (0, f"bootstrap {domain} {out}")
    assert plistlib.loads(out.read_bytes())["Label"] == "com.agent-infra-drill.hub"
    outside = tmp_path / "live.plist"
    outside.write_bytes(mine.read_bytes())
    (root / "link.plist").symlink_to(outside)
    stranger = root / "s.plist"
    stranger.write_bytes(plistlib.dumps({"Label": "com.apple.x"}))
    for path in (outside, root / "link.plist", stranger):
        assert run("bootstrap", domain, str(path)) == (64, ""), path


def test_the_keepers_signals_and_starts_reach_only_the_copys_jobs(shim):
    _, run = shim
    domain = f"gui/{os.getuid()}"
    assert run("kill", "SIGTERM", f"{domain}/com.agent-infra.hub") == (
        0,
        f"kill SIGTERM {domain}/com.agent-infra-drill.hub",
    )
    assert run("kickstart", f"{domain}/com.agent-infra.keeper") == (
        0,
        f"kickstart {domain}/com.agent-infra-drill.keeper",
    )
    assert run("kickstart", "-k", f"{domain}/com.agent-infra.keeper") == (
        0,
        f"kickstart -k {domain}/com.agent-infra-drill.keeper",
    )
    assert run("kill", "SIGTERM", f"{domain}/sh.brew.ollama") == (64, "")


def test_a_plist_of_a_release_script_gets_the_copys_settings_or_is_refused(shim, tmp_path):
    """The keeper's installer writes a plist with a PATH only: as it is, the job would take the live data folder."""
    root, run = shim
    domain = f"gui/{os.getuid()}"
    mine = root / "k.plist"
    mine.write_bytes(
        plistlib.dumps(
            {"Label": "com.agent-infra.keeper", "EnvironmentVariables": {"PATH": "/bin"}}
        )
    )
    assert run("bootstrap", domain, str(mine)) == (64, "")
    forced = {"AGENT_INFRA_DATA": str(root / "data"), "LAUNCHCTL": str(root / "bin" / "launchctl")}
    (root / "state" / "force_env.json").write_text(json.dumps(forced))
    assert run("bootstrap", domain, str(mine))[0] == 0
    loaded = plistlib.loads((root / "jobs" / "com.agent-infra-drill.keeper.plist").read_bytes())
    assert loaded["EnvironmentVariables"] == {"PATH": "/bin", **forced}


def test_the_asked_for_failures(shim):
    root, run = shim
    mine = root / "a.plist"
    mine.write_bytes(plistlib.dumps({"Label": "com.agent-infra.hub"}))
    (root / "state" / "fail_bootstrap_hub").write_text("1")
    assert run("bootstrap", f"gui/{os.getuid()}", str(mine)) == (5, "")
    assert run("bootstrap", f"gui/{os.getuid()}", str(mine))[0] == 0


def test_a_deploys_sync_is_done_by_the_real_uv_without_a_network(tmp_path: Path):
    """The stand-in release needs a real .venv, or the keeper says its Python folder is broken and an ordinary day turns red."""
    said = tmp_path / "said"
    real = tmp_path / "uv.real"
    real.write_text(f'#!/bin/sh\necho "$@ offline=$UV_OFFLINE cache=$UV_CACHE_DIR" >> "{said}"\n')
    real.chmod(0o755)
    settings = tmp_path / "deploy.json"
    settings.write_text(json.dumps({"uv": str(real), "uv_env": {"UV_CACHE_DIR": "/the/cache"}}))
    shim_uv = tmp_path / "uv"
    shim_uv.write_text(deploy_tools.UV.format(python=sys.executable, settings=str(settings)))
    shim_uv.chmod(0o755)
    done = subprocess.run(
        [str(shim_uv), "sync", "--frozen", "--no-dev"], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    assert said.read_text().strip() == "sync --frozen --no-dev offline=1 cache=/the/cache"
