"""SETTINGS-UX, part 2: the other tabs of Settings in a real browser. Going from tab to tab moves only the content; questions are
dialogs that Escape closes with nothing done; what came of a press is in sight and the page stays where it was."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hub.console import setup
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


def hold(p: Any, name: str, times: int = 6) -> None:
    """A key that stays down: one press, then the repeats of the keyboard, over whatever gets the focus meanwhile."""
    text = {"Enter": "\r", " ": " "}[name]
    say = {"key": name, "code": "Space" if name == " " else name, "windowsVirtualKeyCode": ord(text), "text": text}  # fmt: skip
    p.send("Input.dispatchKeyEvent", type="keyDown", **say)
    for _ in range(times):
        p.pump(0.15)
        p.send("Input.dispatchKeyEvent", type="keyDown", autoRepeat=True, **say)
    say.pop("text")
    p.send("Input.dispatchKeyEvent", type="keyUp", **say)


async def test_enter_enter_deletes_nothing(tmp_path):
    def play(p: Any, s: Stage, ask: Any) -> None:
        def there() -> bool:
            row = ask(s.db.fetchone("SELECT 1 FROM rulesets WHERE id='overnight-build'"))
            return row is not None

        assert there()
        p.goto(s.base + "/dashboard/rules?item=overnight-build", 0.4)
        p.click("[data-qa=rules-rename] > summary")
        delete = "document.querySelector('form[hx-post$=\"/preset-delete\"] button')"
        for name in ("Enter", " "):  # held down from the button into the question
            p.js(delete + ".focus()")
            hold(p, name)
            until(p, OPEN, "the question")
            assert p.js(PRESSED) == "Cancel" and there(), name
            key(p, "Escape")
            assert not p.js(OPEN)
            assert p.js(PRESSED).startswith("Delete preset")  # its panel is open again
        p.js(delete + ".focus()")
        key(p, "Enter")
        until(p, OPEN, "the question")
        assert p.js("document.querySelector('[data-qa=rules-confirm-yes]').className") == "danger"
        key(p, "Enter")
        p.pump(0.5)
        assert not p.js(OPEN) and there()

        # a question that switches on may start on its button, but a held key does not answer it either
        p.js("document.querySelector('[data-qa=rules-activate]').focus()")
        hold(p, "Enter")
        until(p, OPEN, "the question to switch it on")
        p.pump(0.4)
        assert p.js(OPEN) and p.js("document.activeElement.className") == "primary"
        key(p, "Escape")

        # Sources: the same, for a feature and for Forget under About you
        p.goto(s.base + "/dashboard/board/settings", 0.4)
        p.js("document.getElementById('part-facts-on').focus()")
        hold(p, "Enter")
        until(p, OPEN, "the question of a feature")
        p.pump(0.4)
        assert p.js(OPEN) and ask(s.db.fetchone("SELECT 1 FROM hub_state WHERE key='facts_mode'")) is None  # fmt: skip
        p.goto(s.base + "/dashboard/board/about", 0.4)
        p.click("[data-qa=board-advanced] > summary")
        p.type_text("[name=phrase]", "Blue Kite")
        hold(p, "Enter")
        until(p, OPEN, "the question before Forget")
        assert p.js(PRESSED) == "Cancel"

    await on_stage(tmp_path, (1280, 800, False), play)


@pytest.mark.parametrize("size", [(1280, 800, False), (390, 844, True)])
async def test_security_system_and_about_you(tmp_path, monkeypatch, size):
    monkeypatch.setattr(setup, "OVERALL_TIMEOUT_S", 600.0)  # the probe ends when the test says so
    refresh = "htmx.ajax('GET', '/dashboard/fragments/setup', {source: '#setup', target: '#setup', swap: 'outerHTML'})"

    def play(p: Any, s: Stage, ask: Any) -> None:
        # Security: the lists that grow scroll in their own box, and pausing still asks
        p.goto(s.base + "/dashboard/security", 0.4)
        assert not p.js(SIDEWAYS)
        for box in ("#services", "#audit .sec-log"):
            assert p.js(f"(() => {{ const b = document.querySelector('{box}'); return b.clientHeight <= 445 && getComputedStyle(b).overflowY === 'auto'; }})()"), box  # fmt: skip
        assert p.js("document.querySelector('#pause-tile [hx-post=\"/dashboard/pause\"]').hasAttribute('hx-confirm')")  # fmt: skip

        # System: the probe answers after he opened two rows, and its answer brings one, moves one and keeps one
        gate, says = asyncio.Event(), {"ssh": "on", "vnc": "off", "sshd": 1}

        async def probe() -> dict[str, Any]:
            await gate.wait()
            return dict(says)

        async def answer() -> None:
            gate.set()
            await s.app.state.setup_remote_state["task"]

        def row(k: str) -> str:
            return f"document.querySelector('#setup [data-key={k}]')"

        s.app.state.setup_probe = probe
        p.goto(s.base + "/dashboard/setup", 0.4)
        assert not p.js(SIDEWAYS)
        assert not p.js(f"!!{row('sshd')}") and p.js(f"{row('ssh')}.matches('.set-fold')")
        p.click("#setup-row-ssh")
        p.click("#setup-row-vnc")
        p.js(row("vnc") + ".scrollIntoView({block: 'center', behavior: 'instant'})")
        assert p.js("scrollY") > 0 and p.js("document.activeElement.id") == "setup-row-vnc"
        assert in_sight(p, "#setup-row-vnc")
        top = p.js(f"{row('vnc')}.getBoundingClientRect().top")
        ask(answer())
        p.js(refresh)
        until(p, f"!!{row('sshd')}", "the answer of the probe")
        assert p.js(f"{row('vnc')}.open") and not p.js(f"{row('sshd')}.open")
        assert not p.js(f"{row('chatgpt')}.open")  # never opened
        assert p.js(f"{row('ssh')}.closest('details').open")  # done now: in sight in its new place
        assert p.js("document.activeElement.id") == "setup-row-vnc"
        assert abs(p.js(f"{row('vnc')}.getBoundingClientRect().top") - top) <= 1

        # what had the keyboard is done as well: the keyboard is on the fold it went to
        says["vnc"] = "on"
        s.app.state.setup_remote_state["at"] = None
        p.js(refresh)
        until(p, f"!{row('vnc')}.matches('.set-fold')", "the second answer")
        assert p.js("document.activeElement.id") == "setup-row-done"

        # About you: Forget asks in a dialog; Escape is no
        p.goto(s.base + "/dashboard/board/about", 0.4)
        assert not p.js(SIDEWAYS)
        p.click("[data-qa=board-advanced] > summary")
        p.type_text("[name=phrase]", "Blue Kite")
        key(p, "Enter")
        until(p, OPEN, "the question")
        assert in_sight(p, "dialog button.danger") and p.js(PRESSED) == "Cancel"
        key(p, "Escape")
        assert not p.js(OPEN)

    await on_stage(tmp_path, size, play)
