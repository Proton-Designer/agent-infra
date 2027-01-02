"""On a phone-size browser without a session: the PIN page, and after the PIN the page and the "#part" that were asked for."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

import pytest

from hub.db.conn import Database
from hub.os import pin
from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

PIN = "482615"


async def _set_pin(path: Path) -> None:
    db = await Database.open(str(path))
    await pin.set_pin(db, PIN)
    await db.close()


@pytest.mark.parametrize("wanted,part", [("/dashboard", "#scratch"), ("/dashboard/setup", "")])
def test_a_link_opened_without_a_session_ends_where_it_pointed(wanted: str, part: str) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-pin-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        qa.hub_cli(tmp, db, "init")
        asyncio.run(_set_pin(db))
        hub, port = qa.start_hub_free(tmp, db)
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = f"http://127.0.0.1:{port}"
        page.size(390, 844, True)
        page.goto(f"{page.origin}{wanted}{part}", 1.0)
        qa.until(page, "location.pathname === '/os/login' && !!document.querySelector('input.pin')", "the PIN page")  # fmt: skip
        page.type_text("input.pin", PIN)
        page.click(".login-form [type=submit]")
        qa.until(page, f"location.pathname === {wanted!r} && location.hash === {part!r}", "the page asked for")  # fmt: skip
        if part:
            qa.until(page, "document.activeElement?.id === 'ph-text' || (!!document.body && !document.getElementById('ph-text'))", "the box")  # fmt: skip
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
