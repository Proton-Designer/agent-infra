"""TASK-206: sender names in the chat surfaces are never cut by their own bubble, at desktop and narrow widths. SKIPPED without a browser."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.console.browser_page import find_browser, run_page

pytestmark = pytest.mark.serial  # a real browser

PAGE = Path(__file__).parent / "js" / "chat_names_test.html"


@pytest.mark.parametrize("window", ["1280,900", "500,900"])  # 500: the narrow and touch rules apply
def test_sender_names_show_in_full(window: str) -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, PAGE, f"--window-size={window}", "--allow-file-access-from-files")
    assert res["n"] == 17 and res["fails"] == [], res
