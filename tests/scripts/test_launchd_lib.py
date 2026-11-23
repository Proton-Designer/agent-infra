"""integrations/launchd/lib.sh launchd_reload (TASK-071) with the stateful fake launchctl, plus the installers that use it.
Live bug: install-hub-node.sh -> 'Bootstrap failed: 5: Input/output error' right after its bootout."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "integrations" / "launchd" / "lib.sh"
LABEL = "com.agent-infra.demo"


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.state, self.log = tmp, tmp / "lcstate", tmp / "lclog"
        self.bin = tmp / "bin"
        self.bin.mkdir()
        fake_launchctl.install(self.bin / "launchctl", self.state, self.log)
        self.plist = tmp / f"{LABEL}.plist"
        self.plist.write_text("<plist/>")

    def flag(self, name: str, value: str = "") -> None:
        (self.state / name).write_text(value)

    def load(self) -> None:
        (self.state / "loaded").mkdir(parents=True, exist_ok=True)
        (self.state / "loaded" / LABEL).write_text("")

    def lines(self, verb: str) -> list[str]:
        t = self.log.read_text() if self.log.exists() else ""
        return [x for x in t.splitlines() if x.startswith(f"launchctl {verb} ")]

    def reload(self, *extra: str, **env: str) -> subprocess.CompletedProcess[str]:
        e = {
            **os.environ, "LAUNCHCTL": str(self.bin / "launchctl"), "LAUNCHD_POLL_S": "0",
            "LAUNCHD_GONE_S": "1", "LAUNCHD_VERIFY_S": "1", **env,
        }  # fmt: skip
        return subprocess.run(
            ["bash", "-c", f'. "{LIB}"; launchd_reload "$@"', "x", LABEL, str(self.plist), *extra],
            env=e, capture_output=True, text=True, timeout=60,
        )  # fmt: skip


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_fresh_install_bootstraps_once_and_verifies(rig):
    r = rig.reload()
    assert r.returncode == 0 and r.stderr == ""
    assert len(rig.lines("bootstrap")) == 1 and (rig.state / "loaded" / LABEL).exists()


def test_reload_over_a_loaded_job_boots_it_out_first(rig):
    rig.load()
    r = rig.reload()
    assert r.returncode == 0, r.stderr
    log = rig.log.read_text()
    assert log.index("bootout") < log.index("bootstrap")


def test_a_job_that_is_not_loaded_is_not_an_error_for_bootout(rig):
    # the fake's bootout exits 3 for an unknown job, like launchd
    assert rig.reload().returncode == 0 and rig.lines("bootout")


def test_eio_then_success_is_retried(rig):
    rig.load()
    rig.flag("eio", "1")
    r = rig.reload()
    assert r.returncode == 0, r.stderr
    assert len(rig.lines("bootstrap")) == 2


def test_eio_on_every_try_but_the_last_still_succeeds_and_one_more_fails(rig):
    rig.flag("eio", "2")  # positive control: the 3rd try is allowed to win
    assert rig.reload().returncode == 0 and len(rig.lines("bootstrap")) == 3
    (rig.state / "loaded" / LABEL).unlink()
    rig.flag("eio", "3")  # three EIOs: give up, say so
    r = rig.reload()
    assert r.returncode == 1 and len(rig.lines("bootstrap")) == 6
    assert (
        f"bootstrap of {LABEL} failed 3 times" in r.stderr
        and f"launchctl bootstrap gui/{os.getuid()} {rig.plist}" in r.stderr
    )


def test_always_failing_bootstrap_exits_1_with_the_manual_command(rig):
    rig.flag("always_fail")
    r = rig.reload()
    assert (
        r.returncode == 1
        and "Input/output error" in r.stderr
        and "by hand" in r.stderr
        and "NOT running" in r.stderr
    )


def test_the_default_wait_for_the_old_job_outlasts_launchds_20s_exit_timeout():
    s = LIB.read_text()
    m = re.search(r"LAUNCHD_GONE_S:-(\d+)", s)
    assert m and int(m.group(1)) >= 25


def test_tries_is_configurable(rig):
    rig.flag("always_fail")
    rig.reload(LAUNCHD_TRIES="5")
    assert len(rig.lines("bootstrap")) == 5


def test_never_gone_fails_without_bootstrapping(rig):
    rig.load()
    rig.flag("never_gone")
    r = rig.reload()
    assert r.returncode == 1 and "still loaded 1s after bootout" in r.stderr
    assert (
        "NOT running" in r.stderr
        and f"launchctl bootstrap gui/{os.getuid()} {rig.plist}" in r.stderr
    )
    assert rig.lines("bootstrap") == []


def test_a_job_that_takes_a_few_polls_to_go_is_waited_for(rig):
    rig.load()
    rig.flag("gone_after", "3")
    r = rig.reload()
    assert r.returncode == 0, r.stderr
    assert len(rig.lines("print")) >= 5 and len(rig.lines("bootstrap")) == 1


def test_already_loaded_counts_as_success(rig):
    rig.load()
    rig.flag("already")
    assert rig.reload().returncode == 0


def test_bootstrap_that_loads_nothing_is_caught_by_the_verify(rig):
    rig.flag("noop")
    r = rig.reload()
    assert (
        r.returncode == 1 and "not loaded after bootstrap" in r.stderr and "NOT running" in r.stderr
    )


def test_loaded_but_not_running_only_warns_and_scheduled_jobs_do_not(rig):
    rig.flag("not_running")
    r = rig.reload()
    assert r.returncode == 0 and "loaded but not running" in r.stderr
    r = rig.reload("--scheduled")
    assert r.returncode == 0 and r.stderr == ""


# ---- the installers use it (no raw bootstrap left) ----

INSTALLERS = [
    "install-hub-node.sh",
    "install-mini-worker.sh",
    "install-selftest.sh",
    "install-tailscaled.sh",
    "install-neo4j-agent.sh",
]


@pytest.mark.parametrize("name", INSTALLERS)
def test_every_installer_sources_the_lib_and_calls_launchd_reload(name):
    s = (ROOT / "integrations" / "launchd" / name).read_text()
    assert 'lib.sh"' in s and "launchd_reload" in s
    assert not re.search(r"(launchctl|\$LAUNCHCTL\"?)\s+bootstrap", s), (
        f"{name} still has a raw bootstrap"
    )


def test_prod_sh_installs_and_restarts_through_the_helper():
    s = (ROOT / "scripts" / "prod.sh").read_text()
    assert "launchd_reload" in s and not re.search(r"launchctl bootstrap", s)


def run_installer(
    rig: Rig, name: str, home: Path, *args: str, **env: str
) -> subprocess.CompletedProcess[str]:
    (rig.bin / "uv").write_text("#!/bin/sh\nexit 0\n")
    (rig.bin / "uv").chmod(0o755)
    e = {
        **os.environ, "HOME": str(home), "PATH": f"{rig.bin}:/usr/bin:/bin", "LAUNCHD_POLL_S": "0",
        "LAUNCHD_GONE_S": "1", "LAUNCHD_VERIFY_S": "0", **env,
    }  # fmt: skip
    return subprocess.run(
        ["bash", str(ROOT / "integrations" / "launchd" / name), *args],
        env=e,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_mini_worker_installer_survives_an_eio_after_bootout(rig, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (rig.state / "loaded").mkdir(parents=True)
    (rig.state / "loaded" / "com.agent-infra.mini-worker").write_text("")
    rig.flag("eio", "2")
    r = run_installer(rig, "install-mini-worker.sh", home)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(rig.lines("bootstrap")) == 3
    rig.flag("always_fail")
    (rig.state / "loaded" / "com.agent-infra.mini-worker").unlink()
    r = run_installer(rig, "install-mini-worker.sh", home)
    assert r.returncode == 1 and "failed 3 times" in r.stderr and "installed" not in r.stdout


def test_tailscaled_installer_survives_an_eio_after_bootout(rig, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    if not Path("/opt/homebrew/opt/tailscale/bin/tailscaled").exists():
        pytest.skip("the installer insists on brew's tailscaled binary")
    rig.flag("eio", "1")
    r = run_installer(rig, "install-tailscaled.sh", home)
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(rig.lines("bootstrap")) == 2


def test_hub_node_installer_survives_an_eio_after_bootout(rig, tmp_path):
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    for n in ("claude", "tmux"):
        (home / ".local" / "bin" / n).write_text("#!/bin/sh\n")
        (home / ".local" / "bin" / n).chmod(0o755)
    rig.flag("eio", "1")
    r = run_installer(
        rig,
        "install-hub-node.sh",
        home,
        "mini",
        RESOLVER_SHELL="sh -c",
        RESOLVE_DIRS=str(home / ".local" / "bin"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(rig.lines("bootstrap")) == 2
