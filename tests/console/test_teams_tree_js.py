"""TASK-161/195: unit tests of the wizard's tree model (hub/dashboard/static/teams_tree.js) and the task popup (teams.js) in a headless browser.

The cases live in tests/console/js/tree_test.html (children under their REAL parent whatever the array order, levels ->
members, the reparent cycle rule, remove moves reports up). There is no node in this repo's toolchain, so the page runs in
a headless Chromium-family browser and writes its result into the DOM. SKIPPED when no browser is installed."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.console.browser_page import find_browser, run_page

pytestmark = pytest.mark.serial  # a real browser

PAGE = Path(__file__).parent / "js" / "tree_test.html"
POPUP = Path(__file__).parent / "js" / "popup_test.html"


def test_tree_model_in_a_browser() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, PAGE)
    assert res["n"] > 60, res
    assert res["fails"] == [], res["fails"]


def test_task_popup_in_a_browser() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, POPUP)
    assert res["n"] >= 20 and res["fails"] == [], res
