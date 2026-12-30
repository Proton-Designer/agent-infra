"""A test that drives a real browser runs in the serial phase of `make check`: beside the `-n` workers a browser starves
and its waits run out. A new browser test without the marker fails here."""

import re
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
# the two ways a test gets a real browser: the shared page helper, or console_qa's finder (as `q`, for a live launch)
USES = re.compile(r"tests\.console\.browser_page|import browser_page|\bq\.find_browser\(")
MARKED = re.compile(r"^pytestmark = .*pytest\.mark\.serial", re.M)


@pytest.mark.guard
def test_every_browser_test_file_is_serial():
    browser = [
        p for p in HERE.rglob("test_*.py") if p != Path(__file__) and USES.search(p.read_text())
    ]
    assert len(browser) >= 22
    assert [str(p.relative_to(HERE)) for p in browser if not MARKED.search(p.read_text())] == []


TIMED = (
    "brain/test_parser.py",
    "console/test_setup.py",
    "delivery/test_inbox.py",
    "public/test_server_stop.py",
    "scripts/test_prod_restart.py",
)


@pytest.mark.guard
def test_make_check_runs_only_browser_files_side_by_side():
    """The Makefile picks by grep what runs side by side in the serial stage: it must be the browser files, never a timed
    one, and every other serial test must still run alone."""
    root = HERE.parent
    plan = subprocess.run(
        ["make", "-n", "check"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    beside = [ln.split() for ln in plan if "-m serial tests/" in ln]
    alone = [ln.split() for ln in plan if "-m serial --ignore=" in ln]
    assert len(beside) == 1 and len(alone) == 1 and "-n" in beside[0] and "-n" not in alone[0]
    asked = [w for w in beside[0] if w.startswith("tests/")]
    browser = {
        str(p.relative_to(root))
        for p in HERE.rglob("test_*.py")
        if p != Path(__file__) and USES.search(p.read_text())
    }
    assert set(asked) == browser
    assert [w for w in alone[0] if w.startswith("--ignore=")] == [f"--ignore={f}" for f in asked]
    assert not browser & {f"tests/{t}" for t in TIMED}
