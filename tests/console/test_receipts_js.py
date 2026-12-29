"""TASK-183: the receipt status line and the "working on it" bubble (receipts.js + chat.css) in a headless browser.

Cases live in tests/console/js/receipts_test.html (a stubbed /dashboard/receipts feeds every state: sent, delivered, read,
working, replied; the room summary and who/when list; hostile agent names stay text). SKIPPED when no browser is installed."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.console.browser_page import find_browser, run_page

pytestmark = pytest.mark.serial  # a real browser

PAGE = Path(__file__).parent / "js" / "receipts_test.html"


def test_receipts_in_a_browser() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, PAGE)
    assert res["n"] > 25, res
    assert res["fails"] == [], res["fails"]
