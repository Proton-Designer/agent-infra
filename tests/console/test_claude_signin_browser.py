"""SIGNIN-FROM-HUB in a real browser, at laptop and phone width: the whole way against a played supervisor, what he has typed
stays, nothing scrolls sideways, the buttons take a finger and the content policy refuses nothing. SIGNIN_SHOTS=<dir> keeps
the pictures."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

SIZES = ((1280, 900, False), (390, 844, True))
LINK = "https://claude.ai/oauth/authorize?code=true&state=" + "x" * 300
SMALL = """[...document.querySelectorAll('.ca-btn, .ca-row input:not([type=hidden])')].filter(e => e.offsetParent)
  .map(e => e.getBoundingClientRect().height).filter(h => h < 43.5)"""


def iso(days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat(timespec="seconds")


def test_signing_in_from_the_hub_in_a_browser() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="signin-")).resolve()
    shots = os.environ.get("SIGNIN_SHOTS")
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        con = sqlite3.connect(db)
        with con:
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")  # fmt: skip
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"

        def host(method: str, path: str, body: dict | None = None) -> Any:
            req = urllib.request.Request(  # noqa: S310
                base + path,
                method=method,
                data=None if body is None else json.dumps(body).encode(),
                headers={"Authorization": f"Bearer {owner}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
                return json.load(r)

        accounts = [
            {"account": "main", "name": "Max, first account", "signed_in": True, "first_end": iso(2), "last_end": iso(5)},
            {"account": "b", "name": "Max, second account", "signed_in": False, "first_end": None, "last_end": None},
        ]  # fmt: skip
        host("PUT", "/v1/machines/mini/metrics", {"metrics": {"accounts": accounts}})

        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        first = '[data-account="mini/main"]'

        def wait(expr: str, what: str) -> None:
            qa.until(page, expr, what)

        def state(want: str) -> None:
            wait(f"document.querySelector('{first}')?.dataset.state === '{want}'", want)

        def picture(name: str, width: int) -> None:
            assert page.js("document.documentElement.scrollWidth") <= width, name
            if shots:
                Path(shots).mkdir(parents=True, exist_ok=True)
                page.shot(Path(shots) / f"{name}-{width}.png")

        for width, height, mobile in SIZES:
            page.size(width, height, mobile)
            page.goto(f"{base}/dashboard", 1.0)
            picture("1-home-due", width)
            # on a computer it is a row of the Decision board; on the phone it is the first card
            where = "#ph-card a.primary" if mobile else "a[data-qa=signin-due]"
            wait(f'!!document.querySelector("{where}[href=\'/dashboard/setup#claude-accounts\']")', "the sign-in due")  # fmt: skip
            page.click(f"{where}[href='/dashboard/setup#claude-accounts']")
            wait("!!document.querySelector('[data-qa=claude-accounts]')", "the block")
            picture("2-accounts", width)
            if mobile:
                assert page.js(SMALL) == []
            page.click(f"{first} .ca-btn")
            state("starting")
            picture("3-starting", width)
            [one] = host("GET", "/v1/hosts/mini/signins")
            path = f"/v1/hosts/mini/signins/{one['id']}"
            host("POST", path, {"state": "link", "link": LINK})
            state("link")
            page.js(f"document.querySelector('{first} input[name=code]').value = 'half-typed'; 1")
            page.pump(2.5)  # longer than the refresh: nothing redraws while he types
            assert page.js(f"document.querySelector('{first} input[name=code]').value") == "half-typed"  # fmt: skip
            picture("4-paste", width)
            if mobile:
                assert page.js(SMALL) == []
            page.click(f"{first} button[type=submit]")
            state("checking")
            host("GET", "/v1/hosts/mini/signins")
            host("POST", path, {"state": "link", "link": LINK, "error": "That code is not complete. Copy all of it."})  # fmt: skip
            state("link")
            picture("5-code-refused", width)
            page.js(f"document.querySelector('{first} input[name=code]').value = 'abc#def'; 1")
            page.click(f"{first} button[type=submit]")
            state("checking")
            host(
                "POST", path, {"state": "done", "until": iso(30), "back": ["lead"], "not_back": []}
            )
            state("done")
            picture("6-done", width)
            page.click(f"{first} .ca-btn")
            state("starting")
            page.click(f"{first} .ca-btn")  # Cancel
            state("none")
            picture("7-cancelled", width)
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
