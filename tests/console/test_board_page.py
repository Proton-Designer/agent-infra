"""BOARD-UI: in a real browser at laptop and phone width, what needs him is on the first screen, nothing scrolls sideways,
empty parts take one line and Board is in the menu."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.facts import service as facts
from hub.items import store
from hub.trust import service as trust
from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

HIM = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t")
PAL = AuthContext("pal", "sdk_worker", "local", "permanent", None, frozenset({"hub:send"}), "t")
SIZES = ((1280, 800, False), (390, 844, True))


async def seed(path: Path) -> None:
    """A board with a yes or no, a question, things to come and facts."""
    db, now, cfg = await Database.open(str(path)), datetime.now(UTC), facts.Config()
    try:
        async with db.write() as c:
            for key in ("facts_mode", "trust_mode"):
                await facts.put_state(c, key, "on", now)
            for n, (title, hours) in enumerate(
                (("Harbor Cafe call", 1), ("Flight to Denver", 30), ("Supplier review", 60), ("A mail that matters", None))
            ):  # fmt: skip
                at = now + timedelta(hours=hours) if hours is not None else None
                await store.upsert(c, store.Seen(
                    kind="calendar" if at else "mail", aliases=(("gmail", f"g{n}"),), seen_at=now, title=title,
                    start_at=at, end_at=at + timedelta(minutes=30) if at else None, outside=True,
                ), now)  # fmt: skip
            await trust.open_tap(c, trust.MONEY, "invoice 7, 40 dollars", "pal", now)
        await facts.add_subject(db, HIM, "Blue Kite", "venture", ["BK"], now)
        await facts.remember(db, HIM, facts.Remember("Blue Kite", "status", "live", category=facts.Category.VENTURE), now, cfg)  # fmt: skip
        await facts.add_subject(db, HIM, "Harbor Cafe", "venture", [], now)
        await facts.remember(db, PAL, facts.Remember("Harbor Cafe", "address", "Harbor Street 1", quote="Harbor Cafe is at Harbor Street 1", origin="his_words"), now, cfg)  # fmt: skip
    finally:
        await db.close()


def _bottom(page: Any, selector: str) -> float:
    return page.js(f"document.querySelector('{selector}').getBoundingClientRect().bottom")


def test_what_needs_him_is_on_the_first_screen_at_both_widths() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="board-page-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)

        def look(name: str) -> None:
            for width, height, mobile in SIZES:
                page.size(width, height, mobile)
                page.goto(f"{base}/dashboard/board", 1.0)
                if shots:
                    page.shot(Path(shots) / f"{name}-{width}.png")
                bar = page.js("(document.querySelector('.tabbar') || {}).offsetHeight || 0")
                assert page.js("document.documentElement.scrollWidth") <= width, (name, width)
                assert page.js("[...document.querySelectorAll('.page, #board-root')].every(e => e.scrollWidth <= e.clientWidth + 1)"), (name, width)  # fmt: skip
                assert _bottom(page, '[data-qa="board-summary"]') <= height - bar, (name, width)
                assert _bottom(page, '[data-qa="board-needs"]') <= height - bar, (name, width)

        look("empty")
        needs = page.js("document.querySelector('[data-qa=board-needs]').innerText")
        assert "Nothing needs you." in needs
        assert page.js("document.querySelector('[data-qa=board-needs]').offsetHeight") <= 110
        assert page.js("document.querySelector('.sheet a[href=\"/dashboard/board\"]') !== null")

        asyncio.run(seed(db))
        look("full")
        # phone: a thing's words have room to be read, not a letter a line
        assert page.js("[...document.querySelectorAll('[data-qa=board-item] .r-name')].every(e => e.offsetWidth >= 170)")  # fmt: skip
        # phone: the answers are big enough for a thumb, and a press works in place
        assert page.js("[...document.querySelectorAll('[data-qa=board-tap] button')].every(b => b.offsetHeight >= 44 && b.offsetWidth >= 44)")  # fmt: skip
        page.js("window.__same = 1")
        page.click('[data-qa="board-tap"] button[value="yes"]')
        qa.until(page, "!document.querySelector('[data-qa=board-tap]') && !!document.querySelector('[data-qa=board-said]')", "the answer")  # fmt: skip
        for name in (
            "critical",
            "routes",
            "subjects",
        ):  # a link in the checklist opens what it points at
            page.click(f'[data-qa="board-setup"] a[href="#setup-{name}"]')
            qa.until(page, f"document.getElementById('setup-{name}').open", f"{name} opened")
            assert page.js("window.__same") == 1 and page.js("location.hash") == f"#setup-{name}"
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
