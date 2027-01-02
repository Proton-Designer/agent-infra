"""scripts/keeper.sh (finds a Python, runs the last version that passed its check) and integrations/launchd/install-keeper.sh."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.scripts import fake_launchctl

ROOT = Path(__file__).resolve().parents[2]


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.data = tmp, tmp / "da ta"  # the real folder has a space in its name as well
        self.repo, self.agents, self.log = tmp / "repo", tmp / "agents", tmp / "log"
        for d in ("scripts", "ops", "integrations/launchd"):
            (self.repo / d).mkdir(parents=True)
        shutil.copy(ROOT / "scripts/keeper.sh", self.repo / "scripts")
        for f in (ROOT / "ops").glob("*.py"):
            shutil.copy(f, self.repo / "ops")
        for f in ("lib.sh", "install-keeper.sh", "com.agent-infra.keeper.plist"):
            shutil.copy(ROOT / "integrations/launchd" / f, self.repo / "integrations/launchd")
        fake_launchctl.install(tmp / "launchctl", tmp / "state", self.log)
        self.data.mkdir()
        self.good = self.data / "run" / "keeper.good"
        self.env = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp), "AGENT_INFRA_DATA": str(self.data),
            "LAUNCHCTL": str(tmp / "launchctl"), "AGENTS_DIR": str(self.agents), "SKIP_LINT": "1",
            "KEEPER_PYTHONS": sys.executable, "LAUNCHD_POLL_S": "0",
        }  # fmt: skip

    def run(
        self, *args: str, script: str = "scripts/keeper.sh", **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(self.repo / script), *args], env={**self.env, **env}, capture_output=True, text=True, timeout=60
        )  # fmt: skip

    def release(self, text: str) -> None:
        """A new version of the program lands in the checkout."""
        (self.repo / "ops" / "keeper_run.py").write_text(text)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_the_version_that_passed_its_check_runs_and_a_broken_one_does_not_replace_it(rig):
    r = rig.run("adopt")
    assert r.returncode == 0 and "runs from now on" in r.stdout, r.stderr
    rig.release("raise SystemExit('broken')\n")
    r = rig.run("adopt")
    assert r.returncode == 1 and "the one before stays" in r.stderr
    r = rig.run("report")
    assert r.returncode == 0 and "practice" in r.stdout, r.stderr
    rig.release("import sys\nprint('new', sys.argv[1:])\n")
    assert "practice" in rig.run("report").stdout  # not before it is adopted
    assert rig.run("adopt").returncode == 0
    assert rig.run("report").stdout == "new ['report']\n"


def test_the_adopted_copy_finds_the_release_that_runs_and_asks_its_check_of_what_is_published(rig):
    """The copy has no scripts beside it: ops/door.py looks in <data>/deploy."""
    assert rig.run("adopt").returncode == 0
    check = rig.data / "deploy" / "scripts" / "tailscale-expose.sh"
    check.parent.mkdir(parents=True)
    check.write_text("#!/bin/sh\nexit 3\n")
    check.chmod(0o755)
    ask = "import sys; sys.path.insert(0, sys.argv[1]); import door; print(door.Look('', data=sys.argv[2]).published())"
    r = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", ask, str(rig.good), str(rig.data)],
        env=rig.env, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert r.stdout == "gone\n", r.stderr


def test_before_any_was_adopted_the_checkouts_own_runs(rig):
    assert rig.run().returncode == 0
    assert (rig.data / "run" / "keeper.json").exists() and not rig.good.exists()


def test_the_job_is_the_program_itself_so_that_a_frozen_run_can_be_ended(rig):
    rig.release("import os\nprint(os.getpid())\n")
    p = subprocess.Popen(
        ["/bin/bash", str(rig.repo / "scripts/keeper.sh")], env=rig.env, stdout=subprocess.PIPE, text=True
    )  # fmt: skip
    assert int(p.communicate(timeout=30)[0]) == p.pid


def test_it_takes_the_first_python_that_works(rig):
    bad = rig.tmp / "bad"
    bad.write_text("#!/bin/sh\nexit 1\n")
    bad.chmod(0o755)
    r = rig.run("check", KEEPER_PYTHONS=f"{rig.tmp}/nothere\n{bad}\n{sys.executable}")
    assert r.returncode == 0 and "can work" in r.stdout


def test_no_python_at_all_is_left_for_the_heartbeat_to_say_and_taken_back(rig):
    said = rig.data / "run" / "say" / "keeper-python.txt"
    assert rig.run(KEEPER_PYTHONS="/nothere").returncode == 1
    assert "no Python works there" in said.read_text()
    assert rig.run().returncode == 0 and not said.exists()


def test_the_installer_takes_the_watchdogs_place_and_says_only_what_it_would_do_by_default(rig):
    script = "integrations/launchd/install-keeper.sh"
    assert "nothing was changed" in rig.run(script=script).stdout and not rig.agents.exists()
    old = rig.agents / "com.agent-infra.watchdog.plist"
    rig.agents.mkdir()
    old.write_text("x")
    loaded = rig.tmp / "state" / "loaded"
    loaded.mkdir(parents=True, exist_ok=True)
    (loaded / "com.agent-infra.watchdog").write_text("")
    r = rig.run("--load", script=script)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (
        sorted(p.name for p in loaded.iterdir()) == ["com.agent-infra.keeper"] and not old.exists()
    )
    job = plistlib.loads((rig.agents / "com.agent-infra.keeper.plist").read_bytes())
    assert job["StartInterval"] == 60 and "KeepAlive" not in job
    assert job["ProgramArguments"] == ["/bin/bash", str(rig.repo / "scripts/keeper.sh")]
    assert rig.good.is_dir()
    assert rig.run("--uninstall", script=script).returncode == 0 and not list(loaded.iterdir())


def test_a_keeper_that_cannot_work_does_not_take_the_watchdog_out(rig):
    rig.release("raise SystemExit('broken')\n")
    rig.agents.mkdir()
    (rig.agents / "com.agent-infra.watchdog.plist").write_text("x")
    r = rig.run("--load", script="integrations/launchd/install-keeper.sh")
    assert r.returncode != 0 and (rig.agents / "com.agent-infra.watchdog.plist").exists()
    assert not rig.log.exists() or "bootout" not in rig.log.read_text()


@pytest.mark.guard
def test_every_file_it_copies_is_all_the_program_needs():
    text = (ROOT / "scripts/keeper.sh").read_text()
    files = next(x for x in text.splitlines() if x.startswith("FILES=")).split('"')[1].split()
    assert all((ROOT / "ops" / f).exists() for f in files)
    assert {p.name for p in (ROOT / "ops").glob("keeper*.py")} <= set(files)
    assert os.access(ROOT / "scripts/keeper.sh", os.X_OK)


def _mtime(path: Path, seconds: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    os.utime(path, (seconds, seconds))


def test_a_version_that_never_ran_does_not_take_the_place_of_the_last_that_did(rig):
    run = rig.data / "run"
    rig.release("import sys\nprint('one')\n")
    assert rig.run("adopt").returncode == 0
    assert not (run / "keeper.unproven").exists()  # nothing before it to go back to
    rig.release("import sys\nprint('two')\n")
    assert rig.run("adopt").returncode == 0 and (run / "keeper.unproven").exists()
    rig.release("import sys\nprint('three')\n")
    assert rig.run("adopt").returncode == 0  # two never left a sign of life
    assert "one" in (run / "keeper.old" / "keeper_run.py").read_text()
    mark = (run / "keeper.unproven").stat().st_mtime
    _mtime(run / "beats" / "keeper.json", mark + 90)  # three has run
    rig.release("import sys\nprint('four')\n")
    assert rig.run("adopt").returncode == 0
    assert "three" in (run / "keeper.old" / "keeper_run.py").read_text()
