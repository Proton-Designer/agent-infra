"""TASK-203: machines.js in a headless browser (keyboard focus and the open popover survive the 30 s refresh). SKIPPED without a browser."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.console.browser_page import find_browser, run_page

pytestmark = pytest.mark.serial  # a real browser

PAGE = Path(__file__).parent / "js" / "machines_test.html"


def test_machine_rows_in_a_browser() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, PAGE)
    assert res["n"] == 6 and res["fails"] == [], res
