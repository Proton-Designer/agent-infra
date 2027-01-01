"""In a real browser: Work has one left and one right edge from top to bottom, nothing is wider than the screen, and the
browser's own one-line previews drop the same marks as the server's. SMALLUI_SHOTS=<dir> keeps pictures; with
SMALLUI_BEFORE=1 only the pictures are taken (to show how it was)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import urllib.request
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa
from tests.console.test_oneline import CASES

pytestmark = pytest.mark.serial  # a real browser

SIZES = ((1720, 1000, False), (1280, 900, False), (390, 844, True))
EDGES = """[...document.querySelectorAll('.t-page > header, .t-page > #health, .t-page > [data-qa=work-projects], .t-page > #loose')]
  .map(e => [Math.round(e.getBoundingClientRect().left), Math.round(e.getBoundingClientRect().right)])"""


def send(base: str, token: str, text: str) -> None:
    req = urllib.request.Request(  # noqa: S310
        base + "/v1/dm/ayman/messages",
        method="POST",
        data=json.dumps({"body": text}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=10).close()  # noqa: S310


def test_work_edges_and_live_previews_in_a_browser() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="small-ui-")).resolve()
    shots = os.environ.get("SMALLUI_SHOTS")
    before = bool(os.environ.get("SMALLUI_BEFORE"))
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        pal = qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")  # fmt: skip
        con = sqlite3.connect(db)
        with con:
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")  # fmt: skip
            con.execute("INSERT INTO goals(id, title, status, created_at, updated_at) VALUES ('P1','Garden shed','active','2026-01-01T00:00:00.000Z','2026-01-01T00:00:00.000Z')")  # fmt: skip
            con.execute("INSERT INTO project_info(goal_id, updated_at) VALUES ('P1','')")
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        said = "**Tasks can now wait for other tasks:** https://hub.example - **How:** open a task that has not started, find `Starts after`"
        send(base, pal, said)
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        for width, height, mobile in SIZES:
            page.size(width, height, mobile)
            for name, path in (("home", "/dashboard"), ("work", "/dashboard/work")):
                page.goto(base + path, 1.5)
                if shots:
                    Path(shots).mkdir(parents=True, exist_ok=True)
                    page.shot(Path(shots) / f"{'before' if before else 'after'}-{name}-{width}.png")
                if before:
                    continue
                assert page.js("document.documentElement.scrollWidth") <= width, name
                if name == "work":
                    edges = page.js(EDGES)
                    assert len(edges) == 4, edges
                    for side in (0, 1):
                        assert max(e[side] for e in edges) - min(e[side] for e in edges) <= 1, (width, edges)  # fmt: skip
        if not before:
            for written, plain in CASES:
                assert page.js(f"Fmt.plain({json.dumps(written)})") == plain, written
            # the chat list that moves by itself
            page.size(1280, 900, False)
            page.goto(base + "/dashboard/channels", 1.5)
            send(base, pal, "## Done\n**All** [green](https://example.com)")
            qa.until(page, "[...document.querySelectorAll('.cprev')].some(e => e.textContent === 'Done All green')", "the live preview")  # fmt: skip
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
