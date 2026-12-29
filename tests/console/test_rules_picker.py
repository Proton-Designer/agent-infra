"""RULES-UI-FIX, in a real browser: the rule picker is never cut off by the card it sits in, and "+ New rule" makes a custom
reminder that then shows in Default."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from hub.agents import service
from tests.console.browser_page import find_browser
from tests.console.test_soft_nav import browser, qa
from tests.delivery.conftest import Live, live  # noqa: F401

pytestmark = pytest.mark.serial  # a real browser

SHOTS = os.environ.get("RULES_SHOTS", "")  # a folder: keep pictures of what the test saw

# true when every clipping ancestor holds the whole list, and the list's own lowest visible point is what is hit there
WHOLE = """(() => {
  const list = document.querySelector('#r-options'), r = list.getBoundingClientRect();
  if (list.hidden || r.height < 100) return 'not open: ' + r.height;
  for (let a = list.parentElement; a && a !== document.body; a = a.parentElement) {
    const s = getComputedStyle(a), b = a.getBoundingClientRect();
    if (s.overflowX + s.overflowY !== 'visiblevisible' && (r.top < b.top - 1 || r.bottom > b.bottom + 1 || r.left < b.left - 1 || r.right > b.right + 1))
      return 'clipped by ' + a.className;
  }
  const hit = document.elementFromPoint(r.left + r.width / 2, Math.min(r.bottom, innerHeight) - 12);
  return list.contains(hit) ? 'whole' : 'covered by ' + (hit && hit.className);
})()"""


def drive(exe: str, base: str, token: str) -> None:
    with browser(exe) as p:
        p.origin = base
        qa.login(p, base, token)
        for width, height, mobile in ((1280, 800, False), (390, 844, True)):
            p.size(width, height, mobile)
            p.goto(base + "/dashboard/rules?item=default", 1.2)
            p.click('[data-qa="rules-add"] > summary')
            p.click('[data-qa="rule-search"]')
            p.pump(0.5)
            assert p.js(WHOLE) == "whole", (width, p.js(WHOLE))
            assert p.js("document.querySelectorAll('#r-options .r-opt[data-key]:not([hidden])').length") > 3  # fmt: skip
            assert p.js("document.documentElement.scrollWidth <= innerWidth"), width
            if SHOTS:
                p.shot(Path(SHOTS) / f"picker-{width}.png")

        p.goto(base + "/dashboard/rules?item=default", 1.2)
        p.click('[data-qa="rules-new-rule"] > summary')
        p.pump(0.3)  # <details> says it opened a moment after the click
        assert p.js("document.activeElement.name") == "custom_name"
        assert "cannot enforce free text" in p.js(
            "document.querySelector('.r-ownwhat').textContent"
        )
        p.js("document.querySelector('[data-qa=rule-new-title]').value = 'Plain English'")
        p.js(
            "document.querySelector('[data-qa=rule-new-text]').value = 'Write to Ayman in plain English'"
        )
        if SHOTS:
            p.shot(Path(SHOTS) / "new-rule-form-390.png")
        p.click('[data-qa="rule-new-add"]')
        p.pump(1.0)
        p.click('[data-qa="rules-confirm-yes"]')
        p.pump(1.2)
        table = p.js("document.querySelector('[data-qa=rules-table]').innerText")
        assert "plain english" in table.lower() and "Write to Ayman in plain English" in table, (
            table
        )


@pytest.mark.asyncio
async def test_the_picker_is_whole_and_a_new_rule_can_be_made(live: Live):  # noqa: F811
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    await service.create_permanent(
        live.hub.app.state.db, None, id="w1", kind="claude_code", tier="local", scopes=[]
    )
    await asyncio.to_thread(drive, exe, live.base, live.hub.admin)


PICKED = "[document.querySelector('.r-composer .r-key').value, document.querySelector('.r-composer .r-custom').value]"


def key(p, name: str, code: int) -> None:
    extra = {"text": "\r"} if name == "Enter" else {}
    p.send(
        "Input.dispatchKeyEvent",
        type="keyDown",
        key=name,
        code=name,
        windowsVirtualKeyCode=code,
        **extra,
    )
    p.send("Input.dispatchKeyEvent", type="keyUp", key=name, code=name, windowsVirtualKeyCode=code)
    p.pump(0.4)


def keys(exe: str, base: str, token: str) -> None:
    with browser(exe) as p:
        p.origin = base
        qa.login(p, base, token)
        p.size(1280, 800, False)
        for own in (False, True):
            p.goto(base + "/dashboard/rules?item=default", 1.2)
            p.click('[data-qa="rules-add"] > summary')
            p.click('[data-qa="rule-search"]')
            p.pump(0.3)
            if (
                own
            ):  # a typed reminder that also matches a preset: the preset must not take its place
                p.send("Input.insertText", text="push")
                p.click('[data-qa="rule-custom"]')
                want = ["", "push"]
            else:
                second = p.js(
                    "document.querySelectorAll('#r-options .r-opt[data-key]')[1].getAttribute('data-key')"
                )
                p.click(f'#r-options .r-opt[data-key="{second}"]')
                want = [second, ""]
            p.pump(0.8)
            assert p.js(PICKED) == want
            key(p, "ArrowDown", 40)  # opens on the chosen one
            assert p.js("document.activeElement.getAttribute('aria-current')") == "true", own
            key(p, "Enter", 13)
            assert p.js(PICKED) == want, own
            p.click(
                '[data-qa="rule-search"]'
            )  # opened by a click, the keyboard starting in the search box
            p.pump(0.3)
            key(p, "Enter", 13)
            assert p.js(PICKED) == want and p.js("document.querySelector('#r-options').hidden"), own


@pytest.mark.asyncio
async def test_the_keyboard_keeps_the_chosen_rule(live: Live):  # noqa: F811
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    await service.create_permanent(
        live.hub.app.state.db, None, id="w1", kind="claude_code", tier="local", scopes=[]
    )
    await asyncio.to_thread(keys, exe, live.base, live.hub.admin)
