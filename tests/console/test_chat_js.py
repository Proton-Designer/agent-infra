"""TASK-170: the chat look and the composer's @mentions (mentions.js, composer.js, chat.js) in a headless browser.

The cases live in tests/console/js/chat_test.html (mention parsing: start of text, punctuation, emails, unknown ids, aliases;
keyboard selection; the one-bar composer; safe markdown; grouping and day separators). There is no node in this repo's toolchain, so the page runs in
a headless Chromium-family browser and writes its result into the DOM. SKIPPED when no browser is installed."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.console.browser_page import find_browser, run_page

pytestmark = pytest.mark.serial  # a real browser

PAGE = Path(__file__).parent / "js" / "chat_test.html"
READABLE = Path(__file__).parent / "js" / "readable_test.html"


def test_chat_and_mentions_in_a_browser() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, PAGE)
    assert res["n"] > 70, res
    assert res["fails"] == [], res["fails"]


def test_readable_messages_in_a_browser() -> None:
    """TASK-197: id chips (and their false positives), lead line, blockquote, pipe table, text-nodes-only."""
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, READABLE)
    assert res["n"] >= 55 and res["fails"] == [], res


def test_a_message_shows_whole_and_only_a_really_long_one_scrolls_in_its_bubble() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    for size in ("1280,900", "500,844"):
        res = run_page(b, PAGE.parent / "message_height_test.html", f"--window-size={size}")
        assert res["n"] >= 10 and res["fails"] == [], (size, res)
