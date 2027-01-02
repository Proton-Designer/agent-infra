"""LESSON-CHECK: `scripts/lesson_check.py` accepts only a check that was seen to fail where the mistake is and to pass where it
is mended. Tried on a throwaway repository with one of each."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import lesson_check

CHECK = """import pytest
from thing import answer

@pytest.mark.guard
def test_answer():
    assert answer() == 42
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", *args], check=True, capture_output=True, text=True).stdout.strip()  # fmt: skip


def commit(repo: Path, body: str) -> str:
    (repo / "thing.py").write_text(body)
    git(repo, "add", "thing.py")
    git(repo, "commit", "-qm", "x")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "pytest.ini").write_text("[pytest]\nmarkers =\n    guard: g\n")
    git(repo, "add", "pytest.ini")
    bad = commit(repo, "def answer():\n    return 41\n")
    other = commit(repo, "nothing = 1\n")  # the check cannot even import here
    commit(repo, "def answer():\n    return 42\n")
    (repo / "test_lesson.py").write_text(
        CHECK
    )  # not committed: today's test goes into the old trees
    monkeypatch.chdir(repo)
    return repo, bad, other


def test_red_where_sent_back_and_green_where_mended(repo, capsys):
    path, bad, _ = repo
    assert lesson_check.main(["--test", "test_lesson.py", "--bad", bad]) == 0
    out = capsys.readouterr().out
    assert "sent back" in out and ": red (" in out and "lesson checked" in out
    assert git(path, "worktree", "list").count("\n") == 0  # the throwaway trees are gone


def test_green_on_both_is_refused(repo):
    assert lesson_check.main(["--test", "test_lesson.py", "--bad", "HEAD"]) == 1


def test_red_for_an_import_error_is_refused(repo, capsys):
    _, _, other = repo
    assert lesson_check.main(["--test", "test_lesson.py", "--bad", other]) == 1
    assert ": broken (" in capsys.readouterr().out


def test_red_for_an_assert_of_the_program_itself_is_refused(repo, capsys):
    path, _, _ = repo
    crash = commit(path, "def answer():\n    assert 1 == 2\n")
    assert lesson_check.main(["--test", "test_lesson.py", "--bad", crash]) == 1
    assert ": broken (" in capsys.readouterr().out


def test_a_check_hand_in_would_not_run_is_refused(repo, capsys):
    path, bad, _ = repo
    (path / "test_lesson.py").write_text(CHECK.replace("@pytest.mark.guard\n", ""))
    assert lesson_check.main(["--test", "test_lesson.py::test_answer", "--bad", bad]) == 1
    assert "not marked guard" in capsys.readouterr().out


def test_a_commit_that_does_not_exist_is_said(repo):
    assert lesson_check.main(["--test", "test_lesson.py", "--bad", "feedfacefeedface"]) == 2
