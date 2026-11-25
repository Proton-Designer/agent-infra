"""TASK-161/195: unit tests of the wizard's tree model (hub/dashboard/static/teams_tree.js) and the task popup (teams.js) in a headless browser.

The cases live in tests/console/js/tree_test.html (children under their REAL parent whatever the array order, levels ->
members, the reparent cycle rule, remove moves reports up). There is no node in this repo's toolchain, so the page runs in
a headless Chromium-family browser and writes its result into the DOM. SKIPPED when no browser is installed."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

PAGE = Path(__file__).parent / "js" / "tree_test.html"
POPUP = Path(__file__).parent / "js" / "popup_test.html"
BROWSERS = (
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "microsoft-edge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
)  # fmt: skip


def _browser() -> str | None:
    for b in BROWSERS:
        if Path(b).exists() or shutil.which(b):
            return b
    return None


def test_tree_model_in_a_browser() -> None:
    b = _browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    with tempfile.TemporaryDirectory() as prof:
        p = subprocess.run(
            [b, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={prof}",
             "--virtual-time-budget=4000", "--dump-dom", PAGE.as_uri()],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    m = re.search(r'<pre id="out">(.*?)</pre>', p.stdout, re.S)
    assert m, f"the test page did not run: {p.stdout[:300]!r} {p.stderr[-300:]!r}"
    out = (
        m.group(1)
        .replace("&quot;", '"')
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    assert out != "PENDING", "the script did not finish"
    res = json.loads(out)
    assert res["n"] > 60, res
    assert res["fails"] == [], res["fails"]


def test_task_popup_in_a_browser() -> None:
    b = _browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    with tempfile.TemporaryDirectory() as prof:
        p = subprocess.run(
            [b, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={prof}",
             "--virtual-time-budget=4000", "--dump-dom", POPUP.as_uri()],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    m = re.search(r'<pre id="out">(.*?)</pre>', p.stdout, re.S)
    assert m, f"the test page did not run: {p.stdout[:300]!r} {p.stderr[-300:]!r}"
    out = (
        m.group(1)
        .replace("&quot;", '"')
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    res = json.loads(out)
    assert res["n"] >= 8 and res["fails"] == [], res
