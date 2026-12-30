"""A test that drives a real browser runs in the serial phase of `make check`: beside the `-n` workers a browser starves
and its waits run out. A new browser test without the marker fails here."""

import re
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
