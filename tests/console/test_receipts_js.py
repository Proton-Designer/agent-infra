"""TASK-183: the receipt status line and the "working on it" bubble (receipts.js + chat.css) in a headless browser.

Cases live in tests/console/js/receipts_test.html (a stubbed /dashboard/receipts feeds every state: sent, delivered, read,
working, replied; the room summary and who/when list; hostile agent names stay text). SKIPPED when no browser is installed."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.console.test_chat_js import _browser

PAGE = Path(__file__).parent / "js" / "receipts_test.html"


def test_receipts_in_a_browser() -> None:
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
    assert res["n"] > 25, res
    assert res["fails"] == [], res["fails"]
