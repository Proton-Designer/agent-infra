"""OFF-NOTES: when a note counts (the job is off on purpose) and when it says nothing (the job should run)."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from ops import offnote, supervise

LABEL = "com.agent-infra.demo"


def note(tmp_path: Path, monkeypatch, until, pid: int | None = None) -> dict:
    monkeypatch.setenv("AGENT_INFRA_OFF_DIR", str(tmp_path / "off"))
    offnote.write(LABEL, 'because "so"\n and more', until, pid or os.getpid())
    got = offnote.read(LABEL)
    assert got is not None
    return got


def test_an_open_stop_counts_for_as_long_as_it_is_there(tmp_path, monkeypatch):
    got = note(tmp_path, monkeypatch, None, pid=999999)  # its writer is long gone
    assert offnote.counts(got) and offnote.counts(
        got, boot="another"
    )  # also after a restart of the Mac
    assert got["why"] == 'because "so" and more' and got["until"] is None
    assert (tmp_path / "off" / f"{LABEL}.json").stat().st_mode & 0o777 == 0o600


def test_a_note_with_an_end_counts_only_while_its_writer_runs(tmp_path, monkeypatch):
    got = note(tmp_path, monkeypatch, time.time() + 600)
    assert offnote.counts(got)
    assert not offnote.counts(got, now=time.time() + 601)  # expired
    assert not offnote.counts(got, boot="another")  # the writer was of another boot
    assert not offnote.counts(
        {**got, "start": got["start"] - 100}
    )  # its number is a stranger's now
    assert not offnote.counts({**got, "pid": 999999})  # the writer is gone
    assert offnote.counts(got, table={})  # `ps` fails: leave the job alone until the note expires
    assert not offnote.counts(
        note(tmp_path, monkeypatch, time.time())
    )  # "should run": a failed reload


def test_the_shell_writes_reads_and_clears(tmp_path):
    env = {**os.environ, "AGENT_INFRA_OFF_DIR": str(tmp_path)}
    tool = str(Path(supervise.__file__).with_name("offnote.py"))

    def run(*args: str) -> int:
        return subprocess.run(
            [sys.executable, "-I", "-S", tool, *args], env=env, timeout=30
        ).returncode

    assert run("counts", LABEL) == 1
    assert run("write", LABEL, "--until", "+600", "--why", "x", "--pid", str(os.getpid())) == 0
    assert run("counts", LABEL) == 0
    assert run("clear", LABEL) == 0 and run("counts", LABEL) == 1 and run("clear", LABEL) == 0
    assert run("write", "../escape") != 0 and not (tmp_path.parent / "escape.json").exists()
