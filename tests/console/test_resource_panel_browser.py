"""The machine panel on the Agents page, in a real browser: a long value beside "Memory" wraps, the name itself never breaks."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import httpx
import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa
from tests.console.test_resource_panel import picture
from tests.machines.test_machines import METRICS

pytestmark = pytest.mark.serial  # a real browser

LONG = "6 GB free for work, and 4 GB more that would come back if what has been idle for a day were closed"
# how many lines the word takes: a word broken in the middle has two boxes
LINES = """[...document.querySelectorAll('#resources .rm-res .rm-row > b')].map(b => { const r = document.createRange();
  r.selectNodeContents(b); return [b.textContent, r.getClientRects().length]; })"""


def test_memory_is_not_broken_beside_a_long_value() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="machine-panel-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        resources = picture()
        resources["resources"][0]["text"] = LONG
        r = httpx.put(
            f"{base}/v1/machines/mini/metrics",
            headers={"Authorization": f"Bearer {owner}"},
            json={"metrics": {**METRICS, "resources": resources}},
        )
        assert r.status_code == 200, r.text
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        for width, height, mobile in ((390, 844, True), (1280, 900, False)):
            page.size(width, height, mobile)
            # without "#resources": going to the same address again would load nothing
            page.goto(f"{base}/dashboard/agents", 1.0)
            qa.until(
                page, "!!document.querySelector('#resources .rm-res .rm-row > b')", "the panel"
            )
            got = page.js(LINES)
            assert ["Memory", 1] in got and all(n == 1 for _, n in got), (width, got)
            assert page.js("document.documentElement.scrollWidth") <= width
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
