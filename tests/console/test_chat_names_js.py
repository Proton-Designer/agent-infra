"""TASK-206: sender names in the chat surfaces are never cut by their own bubble, at desktop and narrow widths. SKIPPED without a browser."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.console.test_teams_tree_js import _browser

PAGE = Path(__file__).parent / "js" / "chat_names_test.html"


@pytest.mark.parametrize("window", ["1280,900", "500,900"])  # 500: the narrow and touch rules apply
def test_sender_names_show_in_full(window: str) -> None:
    b = _browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    with tempfile.TemporaryDirectory() as prof:
        p = subprocess.run(
            [b, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={prof}", f"--window-size={window}",
             "--allow-file-access-from-files", "--virtual-time-budget=4000", "--dump-dom", PAGE.as_uri()],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    m = re.search(r'<pre id="out">(.*?)</pre>', p.stdout, re.S)
    assert m and m.group(1) != "PENDING", f"the test page did not run: {p.stdout[:300]!r}"
    res = json.loads(m.group(1).replace("&quot;", '"'))
    assert res["n"] == 17 and res["fails"] == [], res
