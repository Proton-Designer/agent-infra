"""A scheduled job, noted (ops/job.py, phase 7): start, end, exit code; a run that failed or was killed is an incident."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

JOB = Path(__file__).resolve().parents[2] / "ops" / "job.py"


def start(data: Path, *command: str, ok: str = "", name: str = "backup") -> subprocess.Popen:
    argv = [sys.executable, str(JOB), name, "--every", "26h", *(["--ok", ok] if ok else []), "--", *command]  # fmt: skip
    env = {**os.environ, "AGENT_INFRA_DATA": str(data)}
    return subprocess.Popen(argv, env=env, stderr=subprocess.PIPE, text=True)


def run(data: Path, *command: str, **more: str) -> int:
    p = start(data, *command, **more)
    p.communicate(timeout=30)
    return p.returncode


def note(data: Path) -> dict:
    return json.loads((data / "run" / "jobs" / "backup.json").read_text())


def incidents(data: Path) -> list[tuple[str, str]]:
    path = data / "run" / "incidents.jsonl"
    text = path.read_text() if path.exists() else ""
    return [(x["key"], x["what"]) for x in map(json.loads, text.splitlines())]


def test_a_good_run_is_noted_and_is_no_incident(tmp_path):
    assert run(tmp_path, "/usr/bin/true") == 0
    got = note(tmp_path)
    assert got["every_s"] == 26 * 3600 and got["code"] == 0 and got["good"] == got["end"]
    assert got["first"] <= got["start"] <= got["end"] and incidents(tmp_path) == []


def test_a_failed_run_keeps_the_last_good_end_and_its_code_is_passed_on(tmp_path):
    assert run(tmp_path, "/usr/bin/true") == 0
    good, first = note(tmp_path)["good"], note(tmp_path)["first"]
    assert run(tmp_path, "/bin/sh", "-c", "exit 7") == 7
    got = note(tmp_path)
    assert (got["code"], got["good"], got["first"]) == (7, good, first)
    assert incidents(tmp_path) == [("job:backup", "it ended with an error")]


def test_an_exit_code_named_as_ok_counts_as_run_to_its_end(tmp_path):
    assert run(tmp_path, "/bin/sh", "-c", "exit 1", ok="0,1") == 1
    assert note(tmp_path)["good"] is not None and incidents(tmp_path) == []


def test_a_job_killed_by_the_system_counts_as_failed(tmp_path):
    p = start(tmp_path, "/bin/sleep", "5")  # it outlives the noter and holds the pipe open
    end = time.monotonic() + 10
    while not (tmp_path / "run" / "jobs" / "backup.json").exists() and time.monotonic() < end:
        time.sleep(0.05)
    os.kill(p.pid, signal.SIGKILL)  # the noter itself: nothing writes the end
    p.communicate(timeout=30)
    assert note(tmp_path)["end"] is None and incidents(tmp_path) == []
    assert run(tmp_path, "/usr/bin/true") == 0  # the next run says it
    assert incidents(tmp_path) == [("job:backup", "a run of it did not come to its end")]


def test_a_stop_reaches_the_command_and_is_noted(tmp_path):
    p = start(tmp_path, sys.executable, "-c", "import time; print('up', flush=True); time.sleep(30)")  # fmt: skip
    end = time.monotonic() + 10
    while not (tmp_path / "run" / "jobs" / "backup.json").exists() and time.monotonic() < end:
        time.sleep(0.05)
    time.sleep(0.5)  # the handler is set right after the child starts
    p.terminate()
    p.communicate(timeout=30)
    assert p.returncode == 128 + signal.SIGTERM and note(tmp_path)["code"] == p.returncode


def test_the_command_runs_when_the_notes_cannot_be_written(tmp_path):
    (tmp_path / "run").write_text("a file where the folder should be")
    mark = tmp_path / "ran"
    assert run(tmp_path, "/usr/bin/touch", str(mark)) == 0 and mark.exists()


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["backup", "--every", "26h"],
        ["backup", "--", "true"],
        ["a/b", "--every", "1h", "--", "true"],
    ],  # fmt: skip
)
def test_a_command_line_it_cannot_read_runs_nothing(tmp_path, argv):
    got = subprocess.run([sys.executable, str(JOB), *argv], capture_output=True, text=True, env={**os.environ, "AGENT_INFRA_DATA": str(tmp_path)})  # fmt: skip
    assert got.returncode == 2 and not (tmp_path / "run").exists()


@pytest.mark.guard
def test_every_scheduled_job_of_the_repo_is_started_through_it():
    import plistlib

    root = JOB.parents[1] / "integrations" / "launchd"
    files = {
        "backup": "prod/backup.plist.tmpl",
        **{
            n: f"com.agent-infra.{n}.plist"
            for n in (
                "brain-nightly",
                "disk-sweep",
                "disk-sweep-leaks",
                "selftest",
                "weekly-drills",
                "weekly-probe",
            )
        },  # fmt: skip
    }
    for name, file in files.items():
        args = plistlib.loads((root / file).read_bytes())["ProgramArguments"]
        at = next(i for i, a in enumerate(args) if a.endswith("ops/job.py"))
        assert args[at + 1 : at + 3] == [name, "--every"] and "--" in args, file


def test_the_command_runs_while_another_program_holds_the_lists_lock(tmp_path):
    assert run(tmp_path, "/usr/bin/true") == 0
    lock = os.open(tmp_path / "run" / "incidents.jsonl.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        note_path = tmp_path / "run" / "jobs" / "backup.json"
        note_path.write_text(
            json.dumps({**note(tmp_path), "end": None})
        )  # a note is due before the command
        mark = tmp_path / "ran"
        assert run(tmp_path, "/usr/bin/touch", str(mark)) == 0 and mark.exists()
    finally:
        os.close(lock)
    assert incidents(tmp_path) == [("job:backup", "a run of it did not come to its end")]
