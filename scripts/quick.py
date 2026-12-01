"""make quick (FAST-TESTS): the fast tier while building. Lint and types of what changed, and the tests that belong to it.

    uv run python scripts/quick.py [BASE]        BASE defaults to the merge-base with main

Changed = committed since BASE, plus modified and new files in the checkout. The tests chosen are: every changed test file; for every
changed module, the test files that import it (git grep, by dotted name); and, when nothing imports it, the tests/<area> folder named
like its package. It is a speed-up while working, not the gate: hand-in and ship still run the full `make check`, and this prints how
many test files it left out so nobody mistakes it for the gate.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*cmd: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=check)


def lines(*cmd: str) -> list[str]:
    return [x for x in run(*cmd).stdout.splitlines() if x]


def changed(base: str) -> list[str]:
    names = set(lines("git", "diff", "--name-only", "--diff-filter=d", f"{base}...HEAD"))
    names |= set(lines("git", "diff", "--name-only", "--diff-filter=d", "HEAD"))
    names |= set(lines("git", "ls-files", "--others", "--exclude-standard"))
    return sorted(n for n in names if (ROOT / n).is_file())


def module_of(path: str) -> str:
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def tests_for(files: list[str]) -> list[str]:
    chosen: set[str] = set()
    for f in files:
        if not f.endswith(".py"):
            continue
        if f.startswith("tests/"):
            if Path(f).name.startswith("test_"):
                chosen.add(f)
            elif Path(f).name == "conftest.py" or Path(f).name.endswith(".py"):
                chosen.add(str(Path(f).parent))  # a helper or conftest: everything beside it
            continue
        mod = module_of(f)
        parts = mod.split(".")
        found = set()
        for dotted in (mod, ".".join(parts[:-1])):
            if "." not in dotted:
                continue
            found |= {
                x
                for x in lines("git", "grep", "-l", "-F", dotted, "--", "tests")
                if Path(x).name.startswith("test_")
            }
        if not found:
            guess = ROOT / "tests" / parts[1] if len(parts) > 1 else ROOT / "tests"
            found = {str(guess.relative_to(ROOT))} if guess.is_dir() else set()
        chosen |= found
    return sorted(chosen)


def main(argv: list[str]) -> int:
    base = argv[1] if len(argv) > 1 else (lines("git", "merge-base", "HEAD", "main") or ["HEAD"])[0]
    files = changed(base)
    code = [f for f in files if f.endswith(".py")]
    if not files:
        print("quick: nothing changed since", base[:12])
        return 0
    rc = 0
    if code:
        for title, cmd in (
            ("ruff check", ["uv", "run", "ruff", "check", *code]),
            ("ruff format", ["uv", "run", "ruff", "format", "--check", *code]),
            ("pyright", ["uv", "run", "pyright", *code]),
        ):
            done = subprocess.run(cmd, cwd=ROOT, check=False)
            print(f"quick: {title} => {done.returncode}", flush=True)
            rc = rc or done.returncode
    picked = tests_for(files)
    everything = len(lines("git", "ls-files", "tests/**/test_*.py", "tests/test_*.py"))
    if picked:
        print(
            f"quick: {len(picked)} test targets ({everything} test files in all; the rest run in `make check`)",
            flush=True,
        )
        done = subprocess.run(
            ["uv", "run", "pytest", "-q", "-n", "4", *picked], cwd=ROOT, check=False
        )
        rc = rc or (0 if done.returncode == 5 else done.returncode)  # 5: nothing collected
    else:
        print("quick: no test file belongs to these changes; `make check` is the gate")
    print("quick:", "ok (not the gate: run `make check` before hand-in)" if rc == 0 else "FAILED")
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
