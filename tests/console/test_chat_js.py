"""TASK-170: the chat look and the composer's @mentions (mentions.js, composer.js, chat.js) in a headless browser.

The cases live in tests/console/js/chat_test.html (mention parsing: start of text, punctuation, emails, unknown ids, aliases;
keyboard selection; the one-bar composer; safe markdown; grouping and day separators). There is no node in this repo's toolchain, so the page runs in
a headless Chromium-family browser and writes its result into the DOM. SKIPPED when no browser is installed."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

PAGE = Path(__file__).parent / "js" / "chat_test.html"
READABLE = Path(__file__).parent / "js" / "readable_test.html"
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


def test_chat_and_mentions_in_a_browser() -> None:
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
    assert res["n"] > 70, res
    assert res["fails"] == [], res["fails"]


def test_readable_messages_in_a_browser() -> None:
    """TASK-197: id chips (and their false positives), lead line, blockquote, pipe table, text-nodes-only."""
    b = _browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    with tempfile.TemporaryDirectory() as prof:
        p = subprocess.run(
            [b, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={prof}",
             "--virtual-time-budget=4000", "--dump-dom", READABLE.as_uri()],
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
    assert res["n"] >= 55 and res["fails"] == [], res
