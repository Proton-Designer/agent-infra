"""NIGHT-1 item 23: Theme is Light, Dark or System. System is what a browser that never chose gets, and it follows the Mac without
a reload; a choice is kept and is in place before the first paint, the sign-in page included."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

LIGHT, DARK = "rgb(245, 246, 250)", "rgb(11, 13, 18)"
BG = "getComputedStyle(document.body.parentElement).backgroundColor"
PRESSED = "Array.from(document.querySelectorAll('.side [data-theme-set][aria-pressed=true]')).map(b => b.textContent).join()"
BAR = "document.querySelector('meta[name=theme-color]').content"


def test_light_dark_and_system() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="theme-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base

        def mac(scheme: str) -> None:
            page.send("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": scheme}])  # fmt: skip

        mac("dark")
        qa.login(page, base, owner)
        page.size(1280, 800, False)
        page.goto(base + "/dashboard", 0.5)
        # never chose: System, following the Mac as it changes, with no reload
        assert (page.js(BG), page.js(PRESSED), page.js(BAR)) == (DARK, "System", "#0b0d12")
        page.js("window.same = 1")
        mac("light")
        qa.until(page, f"{BAR} === '#f5f6fa'", "the bar colour follows")
        assert page.js(BG) == LIGHT and page.js("window.same") == 1
        # a choice wins over the Mac and is kept
        page.click(".side [data-theme-set=dark]")
        assert (page.js(BG), page.js(PRESSED)) == (DARK, "Dark")
        page.goto(base + "/dashboard", 0.5)
        assert (page.js(BG), page.js(PRESSED)) == (DARK, "Dark")
        mac("dark")
        page.click(".side [data-theme-set=light]")
        assert (page.js(BG), page.js(PRESSED)) == (LIGHT, "Light")
        # the sign-in page wears it too
        page.goto(base + "/os/login", 0.5)
        assert page.js("getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()") == "#f5f6fa", page.js("location.pathname")  # fmt: skip
        # back to System
        page.goto(base + "/dashboard", 0.5)
        page.click(".side [data-theme-set=system]")
        assert (page.js(BG), page.js(PRESSED)) == (DARK, "System")
        assert page.js("localStorage.getItem('os-theme')") is None
        # the narrow side rail has one button that goes round
        page.size(1000, 800, False)
        page.click(".side .theme-cycle")
        assert page.js(BG) == LIGHT and page.js("localStorage.getItem('os-theme')") == "light"
        # the phone: the three are in the More sheet
        page.size(390, 844, True)
        page.click(".tabbar [data-act=more]")
        page.click(".sheet [data-theme-set=dark]")
        assert page.js(BG) == DARK
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
