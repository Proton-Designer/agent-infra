"""Home's "Oldest" sort stays after the card is redrawn (timed refresh or an action), in a headless browser with the real htmx."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.console.browser_page import find_browser, run_page

pytestmark = pytest.mark.serial  # a real browser


def test_the_oldest_sort_survives_a_refresh() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, Path(__file__).parent / "js" / "home_sort_test.html")
    assert res["n"] == 15 and res["fails"] == [], res


def test_both_sort_buttons_work_with_unchanged_polls() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, Path(__file__).parent / "js" / "home_byteam_test.html")
    assert res["n"] == 7 and res["fails"] == [], res
