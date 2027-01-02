"""NIGHT-3, item 1: the scratch pad in a real browser, laptop and phone: Enter adds and empties the box, half a thought survives
every refresh, a note is handed out in front of one's eyes, and it can be moved. Haiku is a small script here; with PAD_REAL=1 it is
the real one (account in PAD_ACCOUNT)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_board_owners_page import OPEN, key
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

SAYS = {"is_error": False, "usage": {}, "structured_output": {"answers": [
    {"kind": "task", "title": "Order the cable", "part": "", "to": "agent:pal", "project_id": None, "sure": True, "guesses": [], "why": "pal does errands"}
]}}  # fmt: skip
START = """
import asyncio
from hub.scratch import service as scratch
inner = app.router.lifespan_context
from contextlib import asynccontextmanager
@asynccontextmanager
async def with_pad(a):
    async with inner(a):
        t = asyncio.create_task(scratch.loop(app.state.pad))
        yield
        t.cancel()
app.router.lifespan_context = with_pad
uvicorn.run("""
SMALL = """[...document.querySelectorAll('#scratch button, #scratch summary, #scratch select, #scratch textarea')]
  .filter(e => e.offsetParent && !e.closest('[popover]')).map(e => [e.id, e.getBoundingClientRect().height]).filter(x => x[1] > 0 && x[1] < 43.5)"""


def test_the_scratch_pad_in_a_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="pad-")).resolve()
    shots, real = os.environ.get("BOARD_SHOTS"), os.environ.get("PAD_REAL") == "1"
    claude = tmp / "claude"
    claude.write_text(f"#!/bin/sh\ncat >/dev/null\ncat <<'X'\n{json.dumps(SAYS)}\nX\n")
    claude.chmod(0o755)
    account = os.environ.get("PAD_ACCOUNT", str(tmp / "account"))
    binary = shutil.which("claude") if real else str(claude)
    monkeypatch.setattr(
        qa, "HUB_SNIPPET",
        qa.HUB_SNIPPET.replace("wake_enabled=False", f"wake_enabled=False, sorter_accounts=[{account!r}], sorter_claude={binary!r}").replace("uvicorn.run(", START),
    )  # fmt: skip
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        qa.hub_cli(tmp, db, "agent", "create", "sam", "--kind", "sdk_worker", "--tier", "local")
        con = sqlite3.connect(db)
        with con:
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','shadow','')")  # fmt: skip
            # the phone page from before the four screens stays behind its switch: this test is of that page
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('home_phone','old','')")  # fmt: skip
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)

        def wait(expr: str, what: str) -> None:
            qa.until(page, expr, what)

        def shot(name: str) -> None:
            if shots:
                page.shot(Path(shots) / f"pad-{name}.png")

        for width, height, mobile in ((1280, 900, False), (390, 844, True)):
            page.size(width, height, mobile)
            page.goto(f"{base}/dashboard/home-next", 1.0)
            words = f"order a new cable for the desk, size {width}"
            page.js("document.getElementById('pad-text').focus()")
            page.send("Input.insertText", text=words)
            key(page, "Enter")
            wait(f"document.getElementById('pad-list').textContent.includes({words!r})", "the note")
            wait("document.getElementById('pad-text').value === ''", "an empty box")
            assert page.js("document.activeElement.id") == "pad-text"
            assert page.js("document.documentElement.scrollWidth") <= width
            shot(f"{width}-waiting")
            if mobile:
                assert page.js(SMALL) == []

            # half a thought stays through both refreshes
            page.send("Input.insertText", text="half a thou")
            page.js("htmx.trigger('#pad-list', 'refresh'); htmx.trigger('#hx-root', 'refresh'); 1")
            wait("!document.querySelector('.htmx-request')", "settled")
            assert page.js("document.getElementById('pad-text').value") == "half a thou"
            page.js("document.getElementById('pad-text').value = ''; 1")

            # an edit box that is open is not redrawn away
            page.click("[data-pad-edit]")
            page.js("htmx.trigger('#pad-list', 'refresh'); 1")
            assert page.js("!!document.querySelector('#pad-list form.h-padform:not([hidden])')")
            # what is typed in it survives another press, and the note does not go out meanwhile
            page.send("Input.insertText", text=" and a plug")
            wait("!document.querySelector('.htmx-request')", "the clock is stopped")
            page.js(
                "document.querySelector('#pad-delay').dispatchEvent(new Event('change', {bubbles: true})); 1"
            )
            wait(
                "document.querySelector('[data-qa=pad-state]').textContent.includes('30 min')",
                "it waits for the edit",
            )
            wait(
                "(document.querySelector('#pad-list form.h-padform:not([hidden]) textarea') || {value: ''}).value.endsWith(' and a plug')",
                "the edit is still open",
            )
            page.click("#pad-list form.h-padform:not([hidden]) button")
            wait(
                "document.querySelector('.h-padtext').textContent.endsWith(' and a plug')", "saved"
            )

            page.click("#pad-list [id^=ps-]")
            wait("document.querySelector('[data-qa=pad-row]').dataset.state !== 'waiting' && document.querySelector('[data-qa=pad-row]').dataset.state !== 'routing'", "handed out")  # fmt: skip
            shot(f"{width}-sent")
            if not real:
                assert "pal" in page.js("document.querySelector('[data-qa=pad-route]').textContent")
                page.click("#pad-list [id^=pm-]")
                wait(f"{OPEN} !== ''", "who else")
                shot(f"{width}-move")
                page.click("#pad-list .n-pop:popover-open button", "sam")
                wait("(document.querySelector('[data-qa=pad-said]') || {textContent: ''}).textContent.includes('sam has it now')", "moved")  # fmt: skip
                assert page.js(OPEN) == ""  # chosen: the menu does not come back
                shot(f"{width}-moved")
            page.click("#pad-list [id^=pr-]")
            wait(f"!document.getElementById('pad-list').textContent.includes({words!r})", "cleared")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
