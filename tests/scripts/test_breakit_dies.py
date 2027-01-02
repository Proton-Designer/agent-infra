"""The drill's way to make a service that does not stay up (scripts/breakit/dies.py): the fault file kills it, and nothing else."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def run(fault: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "scripts.breakit.dies", str(fault), *argv],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip


def test_without_the_file_the_module_runs_with_its_own_arguments(tmp_path):
    got = run(tmp_path / "none", "calendar", "2027")
    assert got.returncode == 0 and "2027" in got.stdout


@pytest.mark.parametrize("seconds", ["0", "0.5"])
def test_with_the_file_the_start_ends_itself_before_the_module_runs(tmp_path, seconds):
    fault = tmp_path / "die"
    fault.write_text(seconds)
    got = run(fault, "calendar", "2027")
    assert got.returncode == 1 and got.stdout == "" and "does not start" in got.stderr


def test_a_later_death_comes_while_the_module_runs(tmp_path):
    (tmp_path / "die").write_text("1.5")
    # a module that would run for a minute
    (tmp_path / "slow_one.py").write_text("import time\nprint('up', flush=True)\ntime.sleep(60)\n")
    got = subprocess.run(
        [sys.executable, "-m", "scripts.breakit.dies", str(tmp_path / "die"), "slow_one"],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
        env={"PYTHONPATH": f"{ROOT}:{tmp_path}", "PATH": "/usr/bin:/bin"},
    )  # fmt: skip
    assert got.returncode == 1 and got.stdout == "up\n"
