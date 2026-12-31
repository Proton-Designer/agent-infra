"""CLOUD-RUN (item 14): the caps, the task text, the start through a terminal of its own, and the report read back from its branch without
a checkout. The script the cloud machine runs is run here for real, against a local remote; `claude` is a fake."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("cloud_run", ROOT / "scripts/cloud_run.py")
assert _spec and _spec.loader
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)

SESSION = "session_01Abcdefghijklmnop"


def git(cwd: Path, *a: str) -> str:
    who = ["-c", "user.name=Some One", "-c", "user.email=one@example.test"]
    return subprocess.run(["git", *who, *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()  # fmt: skip


@pytest.fixture
def repo(tmp_path, monkeypatch):
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(tmp_path, "clone", "-q", str(remote), str(work))
    (work / "a.txt").write_text("a")
    git(work, "add", "a.txt")
    git(work, "commit", "-q", "-m", "one")
    git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    git(work, "fetch", "-q")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    fake = bin_ / "claude"
    fake.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        f"open({str(tmp_path / 'asked.json')!r}, 'w').write(json.dumps([sys.argv[1:], os.isatty(0), os.isatty(1)]))\n"
        "print(os.environ.get('FAKE_SAYS') or 'Created cloud session: x\\nView: https://claude.ai/code/"
        + SESSION
        + "?m=0')\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setattr(cr, "STATE", tmp_path / "state/runs.json")
    monkeypatch.chdir(work)
    return tmp_path


def test_start_gives_claude_a_terminal_and_the_whole_script_and_remembers_the_run(repo, capsys):
    sha = git(repo / "work", "rev-parse", "HEAD")
    assert cr.main(["start", "HEAD", "full-1", "--cmd", "echo 'a b' && false"]) == 0
    assert SESSION in capsys.readouterr().out
    (argv, stdin, stdout) = json.loads((repo / "asked.json").read_text())
    assert argv[0] == "--cloud" and stdin and stdout
    assert f"SHA={sha}; TOPIC=full-1; CMD='echo '\"'\"'a b'\"'\"' && false'; LIMIT=3600" in argv[1]
    [row] = cr.load()
    assert (row["topic"], row["sha"], row["session"]) == ("full-1", sha, SESSION)
    assert cr.main(["start", "HEAD", "full-1"]) == 2  # a name is used once
    assert cr.main(["list"]) == 0 and "running   full-1" in capsys.readouterr().out
    assert cr.main(["result", "full-1"]) == 3


def test_what_is_not_pushed_or_badly_named_is_refused_before_anything_starts(repo, capsys):
    (repo / "work/b.txt").write_text("b")
    git(repo / "work", "add", "b.txt")
    git(repo / "work", "commit", "-q", "-m", "local")
    assert cr.main(["start", "HEAD", "x1"]) == 2 and "push its branch" in capsys.readouterr().err
    assert cr.main(["start", "HEAD~1", "x1; rm"]) == 2 and cr.main(["start", "nope", "x1"]) == 2
    assert not (repo / "asked.json").exists() and cr.load() == []


@pytest.mark.parametrize(
    "says", ["Trust this repository? No, exit", "You are over your plan limit"]
)
def test_a_start_that_made_no_session_is_said_and_not_counted(repo, monkeypatch, capsys, says):
    monkeypatch.setenv("FAKE_SAYS", says)
    assert cr.main(["start", "HEAD", "x1"]) == 2
    err = capsys.readouterr().err
    assert ("a folder you already use" in err) or ("over your plan limit" in err)
    assert cr.load() == []


def test_the_caps_count_what_runs_and_what_was_started():
    now = time.time()
    rows = [{"topic": f"t{i}", "at": now - 60} for i in range(cr.MAX_RUNNING)]
    with pytest.raises(cr.Refused, match="are going"):
        cr.check_caps(rows, set(), now)
    cr.check_caps(rows, {"t0"}, now)  # one has reported
    cr.check_caps([{**r, "at": now - cr.SILENT_AFTER_S - 1} for r in rows], set(), now)
    many = [{"topic": f"t{i}", "at": now - 60} for i in range(cr.MAX_STARTS_PER_HOUR)]
    with pytest.raises(cr.Refused, match="last hour"):
        cr.check_caps(many, {r["topic"] for r in many}, now)


def run_script(repo: Path, sha: str, topic: str, cmd: str) -> str:
    """The script exactly as the cloud session gets it, with its /tmp paths moved into the test's folder."""
    text = cr.task(sha, topic, cmd, 2)
    script = text.split("```bash\n", 1)[1].rsplit("```", 1)[0].replace("/tmp/", f"{repo}/cloud-")
    clone = repo / f"clone-{topic}"
    git(repo, "clone", "-q", str(repo / "remote.git"), str(clone))
    uv = repo / "bin/uv"
    uv.write_text("#!/bin/sh\nexit 0\n")
    uv.chmod(0o755)
    if not any((Path(p) / "timeout").exists() for p in os.environ["PATH"].split(":")):
        t = repo / "bin/timeout"  # macOS has none
        t.write_text('#!/bin/sh\nshift\nexec "$@"\n')
        t.chmod(0o755)
    r = subprocess.run(["bash", "-c", script], cwd=clone, capture_output=True, text=True)
    return r.stdout + r.stderr


def test_the_report_of_a_failed_run_comes_back_without_a_checkout(repo, capsys):
    work = repo / "work"
    sha = git(work, "rev-parse", "HEAD")
    assert cr.main(["start", sha, "t1"]) == 0
    says = "FAILED tests/x.py::test_a - assert 1 == 2"
    out = run_script(repo, sha, "t1", f"echo '{says}'; echo '= 1 failed, 9 passed in 3.2s ='; exit 1")  # fmt: skip
    assert "REPORT PUSHED, exit 1" in out, out
    before = git(work, "status", "--short"), git(work, "rev-parse", "HEAD")
    capsys.readouterr()
    assert cr.main(["result", "t1"]) == 1
    said = capsys.readouterr().out
    assert says in said and "1 failed, 9 passed in 3.2s" in said and sha[:12] in said
    assert (git(work, "status", "--short"), git(work, "rev-parse", "HEAD")) == before
    assert git(work, "ls-tree", "--name-only", "FETCH_HEAD") == "cloud-run.json"
    # by the person whose commit was run, never by a machine account
    assert git(work, "log", "-1", "--format=%an %ae", "FETCH_HEAD") == "Some One one@example.test"
    assert cr.main(["list"]) == 0 and "reported  t1" in capsys.readouterr().out


def test_a_passed_run_is_exit_0_and_a_report_about_another_commit_is_refused(repo, capsys):
    sha = git(repo / "work", "rev-parse", "HEAD")
    assert cr.main(["start", sha, "t2"]) == 0
    assert "exit 0" in run_script(repo, sha, "t2", "echo '9 passed in 1.0s'")
    assert cr.main(["result", "t2"]) == 0
    cr.save([{**cr.load()[0], "sha": "0" * 40}])
    assert cr.main(["result", "t2"]) == 2 and "asked was" in capsys.readouterr().err
