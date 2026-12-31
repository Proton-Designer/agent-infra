"""SETTINGS-UX, part 2: the other tabs of Settings in a real browser. Going from tab to tab moves only the content; questions are
dialogs that Escape closes with nothing done; what came of a press is in sight and the page stays where it was."""

from __future__ import annotations

from typing import Any

import pytest

from tests.console.settings_stage import Stage
from tests.console.test_settings_browser import in_sight, key, on_stage, until

pytestmark = pytest.mark.serial  # a real browser

TABS = ("/dashboard/board/settings", "/dashboard/rules", "/dashboard/security", "/dashboard/setup", "/dashboard/board/about")  # fmt: skip
STRIP = "(() => { const r = document.querySelector('nav.n-tabs').getBoundingClientRect(), a = [...document.querySelectorAll('nav.n-tabs a')].map(x => Math.round(x.getBoundingClientRect().left)); return [Math.round(r.left), Math.round(r.width), Math.round(r.top), a]; })()"
SIDEWAYS = "document.documentElement.scrollWidth > innerWidth"
OPEN = "!!document.querySelector('dialog.set-dlg[open]')"
PRESSED = "document.activeElement.textContent.trim()"


async def test_the_tabs_keep_their_place(tmp_path):
    def play(p: Any, s: Stage, ask: Any) -> None:
        seen = []
        for path in TABS:
            p.goto(s.base + path, 0.3)
            seen.append(p.js(STRIP))
            assert not p.js(SIDEWAYS), path
        assert all(x == seen[0] for x in seen), seen

    await on_stage(tmp_path, (1280, 800, False), play)


async def test_rules_ask_in_a_dialog_and_answer_where_he_is(tmp_path):
    def play(p: Any, s: Stage, ask: Any) -> None:
        p.goto(s.base + "/dashboard/rules?item=overnight-build", 0.4)
        go = "[data-qa=rules-activate]"
        p.click(go)
        until(p, OPEN, "the question")
        assert in_sight(p, "[data-qa=rules-confirm-yes]")
        key(p, "Escape")
        assert not p.js(OPEN) and p.js(PRESSED).startswith("Activate")
        assert "Overnight build in force" not in p.js(
            "document.getElementById('rules-root').innerHTML"
        )
        at = p.js("scrollY")
        p.click(go)
        until(p, OPEN, "the question again")
        p.click("[data-qa=rules-confirm-yes]")
        until(p, "!!document.querySelector('#rules-root > .rules-note')", "what came of it")
        assert not p.js(OPEN) and in_sight(p, "#rules-root > .rules-note")
        assert at == 0 or p.js("scrollY") > 0  # not thrown to the top
        assert "Overnight build in force" in p.js("document.getElementById('rules-root').innerHTML")
        p.click("[data-qa=rules-back-to-default]")
        until(p, OPEN, "the question for the way back")
        p.click("dialog [data-close]")
        assert not p.js(OPEN) and p.js(PRESSED).startswith("Back to default")

    await on_stage(tmp_path, (1280, 800, False), play)
