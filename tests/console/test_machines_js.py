"""TASK-203: machines.js in a headless browser (keyboard focus and the open popover survive the 30 s refresh). SKIPPED without a browser."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.console.test_teams_tree_js import _browser

PAGE = Path(__file__).parent / "js" / "machines_test.html"


def test_machine_rows_in_a_browser() -> None:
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
    assert m and m.group(1) != "PENDING", f"the test page did not run: {p.stdout[:300]!r}"
    res = json.loads(m.group(1).replace("&quot;", '"'))
    assert res["n"] == 6 and res["fails"] == [], res
