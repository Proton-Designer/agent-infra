"""LESSON-CHECK: a lesson from a review is learned when a check refuses the mistake, and the check was seen to do it.

    uv run python scripts/lesson_check.py --test tests/x.py::name --bad SHA [--good SHA]

The test file as it is NOW is put into a throwaway worktree of the commit that was sent back and run there: it must fail on its
assertion (an import or fixture error does not count, it proves nothing). Then into the mended commit (--good, default HEAD): it
must pass. And it must be marked `guard`, so that `make handin` runs it before every hand-in. Ends with 0 only when all three hold.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

ASSERTION = (
    "assert",
    "AssertionError",
    "Failed:",
)  # how a junit failure that is the test's own verdict begins
TIMEOUT_S = 600


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()  # fmt: skip


@contextmanager
def tree(repo: Path, rev: str, test_file: str) -> Iterator[Path]:
    """A worktree of `rev` with today's test file in it; removed afterwards."""
    with tempfile.TemporaryDirectory(prefix="lesson-") as tmp:
        at = Path(tmp).resolve() / "tree"
        git(repo, "worktree", "add", "--quiet", "--detach", str(at), rev)
        try:
            (at / test_file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(repo / test_file, at / test_file)
            yield at
        finally:
            git(repo, "worktree", "remove", "--force", str(at))


def pytest(at: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(at),
        "PYTHONDONTWRITEBYTECODE": "1",
    }  # that tree's code, not the installed one
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args]
    try:
        return subprocess.run(command, cwd=at, env=env, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)  # fmt: skip
    except subprocess.TimeoutExpired:  # no result file: "broken"
        return subprocess.CompletedProcess(command, 124, "", "")


def _in_a_test(trace: str) -> bool:
    """Was it raised in a test file? An `assert` of the program itself is a crash there, not the test's verdict."""
    places = re.findall(r"^(\S+\.py):\d+: ", trace, re.M)
    return bool(places) and (
        Path(places[-1]).name.startswith("test_") or places[-1].startswith("tests/")
    )


def verdict(junit: Path) -> tuple[str, str]:
    """("green" | "red" | "broken", one line why). Red means every failure is the test's own assertion."""
    if not junit.is_file():
        return "broken", "pytest wrote no result"
    cases = list(ET.parse(junit).getroot().iter("testcase"))
    if not cases:
        return "broken", "no test ran"
    failed: list[str] = []
    for case in cases:
        for part in case:
            said = (part.get("message") or "").strip()
            line = said.splitlines()[0][:200] if said else part.tag
            if part.tag == "error" or part.tag == "skipped":
                return "broken", f"{part.tag}: {line}"
            if part.tag == "failure":
                if not said.startswith(ASSERTION) or not _in_a_test(part.text or ""):
                    return "broken", f"failed, but not on its assertion: {line}"
                failed.append(line)
    return ("red", failed[0]) if failed else ("green", f"{len(cases)} passed")


def run_at(repo: Path, rev: str, test: str) -> tuple[str, str, bool]:
    """(verdict, why, every chosen test is marked guard) of today's test on `rev`."""
    with tree(repo, rev, test.split("::")[0]) as at:
        junit = at.parent / "result.xml"
        pytest(at, test, f"--junitxml={junit}")
        what, why = verdict(junit)
        unmarked = pytest(at, "--collect-only", "-m", "not guard", test)
        return (
            what,
            why,
            unmarked.returncode == 5,
        )  # 5: nothing is left over once the guard tests are taken away


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--test", required=True, help="tests/x.py or tests/x.py::name")
    p.add_argument("--bad", required=True, help="the commit that was sent back")
    p.add_argument("--good", default="HEAD", help="the mended commit (default HEAD)")
    a = p.parse_args(argv)
    repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel"))
    if not (repo / a.test.split("::")[0]).is_file():
        print(f"no such test file: {a.test}")
        return 2
    ok = True
    for name, rev, want in (("sent back", a.bad, "red"), ("mended", a.good, "green")):
        try:
            sha = git(repo, "rev-parse", "--verify", "--short=8", f"{rev}^{{commit}}")
        except subprocess.CalledProcessError:
            print(f"no such commit: {rev}")
            return 2
        what, why, guard = run_at(repo, sha, a.test)
        print(f"{name} {sha}: {what} ({why}){'' if what == want else f'  <- must be {want}'}")
        ok = ok and what == want
        if name == "mended" and not guard:
            print(
                "not marked guard: add @pytest.mark.guard (or pytestmark), else `make handin` does not run it"
            )
            ok = False
    print("lesson checked" if ok else "lesson NOT checked")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
