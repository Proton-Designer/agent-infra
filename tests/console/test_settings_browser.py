"""SETTINGS-UX: the Settings screen in a real browser with 600 chats, by mouse, keys and at phone width: what is broken can be repaired
from its row; the chats are filtered as he types; the Save bar is always in sight; a wrong password keeps ticks, search and scroll;
unsaved ticks are never lost silently; what came of a press is said in the row it was made in, and the keyboard goes back there."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.console.browser_page import find_browser
from tests.console.settings_stage import NASTY, WORD, Stage, stage
from tests.console.test_soft_nav import browser, qa, until

pytestmark = pytest.mark.serial  # a real browser

PAGE = "/dashboard/board/settings"
KEYS = {"Escape": 27, "Enter": 13, "ArrowDown": 40, "ArrowUp": 38, " ": 32}
SHOWN = "[...document.querySelectorAll('#chats-list .set-chat')].filter(l => l.getClientRects().length).map(l => l.querySelector('strong').textContent)"
SUM = "document.getElementById('chats-sum').textContent"
FOCUS = "document.activeElement.id"
TAB = """(() => { const s = document.querySelector('nav.n-tabs'), b = s.getBoundingClientRect(), a = s.querySelector('a.on').getBoundingClientRect(),
  q = (s.querySelector('.n-bell') || {getBoundingClientRect: () => ({left: b.right})}).getBoundingClientRect();
  return b.height < 50 && b.right <= innerWidth && a.left >= b.left - 1 && a.right <= q.left + 1; })()"""
DLG = "document.getElementById('chats-dlg').open"
ASK = "document.getElementById('set-ask').open"
WIDE = "[document.documentElement, document.getElementById('board-root'), document.getElementById('chats-dlg')].every(e => e.scrollWidth <= e.clientWidth + 1)"
SMALL = """[...document.querySelectorAll('#board-root button, #board-root select, #board-root summary, .set-chat, #board-root input')]
  .filter(e => e.getClientRects().length && !['checkbox', 'hidden'].includes(e.type) && !e.classList.contains('n-sw') && !e.closest('.n-seg'))
  .map(e => [e.id || e.textContent.trim().slice(0, 30), e.getBoundingClientRect().height]).filter(x => x[1] < 43.5)"""


def key(p: Any, name: str) -> None:
    text = {"Enter": "\r", " ": " "}.get(name, "")
    code = "Space" if name == " " else name
    for kind in ("keyDown", "keyUp"):
        more = {"text": text} if text and kind == "keyDown" else {}
        p.send("Input.dispatchKeyEvent", type=kind, key=name, code=code, windowsVirtualKeyCode=KEYS[name], **more)  # fmt: skip


def said(row: str) -> str:
    return f"(document.querySelector('#{row} .rules-note') || {{}}).textContent || ''"


def in_sight(p: Any, sel: str) -> bool:
    return bool(p.js(f"(() => {{ const r = document.querySelector('{sel}').getBoundingClientRect(); return r.height > 0 && r.top >= 0 && r.bottom <= innerHeight; }})()"))  # fmt: skip


def tick(p: Any, name: str) -> None:
    """On the name, not on the box: the whole row is the target."""
    p.click("#chats-list .set-chat strong", name)


def focused(p: Any, id_: str) -> None:
    until(
        p, f"{FOCUS} === '{id_}'", f"the keyboard on {id_}"
    )  # htmx settles a moment after it swapped


def choose(p: Any) -> None:
    p.click("#choose-chats")
    until(p, "!!document.getElementById('chats-list')", "the chats")
    p.pump(0.2)  # htmx settles a moment after it swapped


async def on_stage(tmp_path: Path, size: tuple[int, int, bool], play: Any, **state: Any) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    async with stage(tmp_path) as s:
        await s.mixed()
        await s.choose("Family", "Tenure")
        for k, v in state.items():
            await s.put(k, v)
        loop = asyncio.get_running_loop()

        def ask(what: Any) -> Any:
            return asyncio.run_coroutine_threadsafe(what, loop).result(30)

        def run() -> None:
            with browser(exe) as p:
                p.origin = s.base
                p.size(*size)
                p.send("Emulation.setTouchEmulationEnabled", enabled=size[2])
                qa.login(p, s.base, s.owner)
                p.goto(s.base + PAGE, 0.3)
                play(p, s, ask)
                assert p.problems == []

        await asyncio.to_thread(run)


async def test_choosing_chats(tmp_path):
    def play(p: Any, s: Stage, ask: Any) -> None:
        choose(p)
        assert p.js(f"{SHOWN}.length") == 412 and p.js(f"{SHOWN}.slice(0, 2)") == [
            "Family",
            "Tenure",
        ]
        assert p.js(FOCUS) == "chat-search" and p.js("document.getElementById('chats-go').disabled")
        assert not in_sight(p, "#chats-password")  # nothing to add, nothing to type
        # his own first, then by newest message; ticking moves nothing
        first = ["Family", "Tenure", "100K MRR", "Wealth Nexus AI", "The Fam", "Senior Trip 2025"]
        assert p.js(f"{SHOWN}.slice(0, 6)") == first
        tick(p, "The Fam")
        assert p.js(f"{SHOWN}.slice(0, 6)") == first
        tick(p, "The Fam")
        # as he types, in both kinds, without the server; without accents and by number too
        for typed, first in (("DALL", "~// DALLAS//~"), ("محمد", "عائلة محمد 🌙"), ("elektrizitaten", "Donaudampfschiff"), ("555 000 7919", "+15550007919"), ("<img", NASTY)):  # fmt: skip
            p.js("document.getElementById('chat-search').value = ''")
            p.type_text("#chat-search", typed)
            found = p.js(SHOWN)
            assert any(n.startswith(first) for n in found) and len(found) < 9, (typed, found)
        p.type_text("#chat-search", "zzz")
        assert p.js(SHOWN) == [] and "No chat goes by" in p.js(
            "document.getElementById('chats-none').textContent"
        )
        key(p, "Escape")  # the search first, then the dialog
        assert p.js("document.getElementById('chat-search').value") == "" and p.js(DLG)
        # by keys: down into the list, space ticks
        for k in ("ArrowDown", "ArrowDown", "ArrowDown", " "):
            key(p, k)
        assert p.js(SUM) == "3 chosen · 1 to add" and in_sight(p, "#chats-password")
        tick(p, "Family")
        assert p.js(SUM) == "2 chosen · 1 to add, 1 to remove"
        p.click("[data-kind=on]")
        assert p.js(SHOWN) == ["Tenure", "100K MRR"]
        p.click("[data-kind=g]")

        # the wheel at the end of the list: the page behind stands still, and is where it was after closing
        behind = p.js("scrollY")
        p.js("document.getElementById('chats-list').scrollTop = 1e6")
        at = p.js("(() => { const r = document.getElementById('chats-list').getBoundingClientRect(); return [r.x + 100, r.y + 100]; })()")  # fmt: skip
        for _ in range(3):
            p.send("Input.dispatchMouseEvent", type="mouseWheel", x=at[0], y=at[1], deltaX=0, deltaY=400)  # fmt: skip
        p.pump(0.5)
        assert p.js("scrollY") == behind and p.js("document.documentElement.scrollHeight > innerHeight + 400")  # fmt: skip

        # far down, in a search, with a wrong password: nothing moves but the foot
        p.js("document.getElementById('chats-list').scrollTop = 900")
        p.type_text("#chats-password", "nope nope")
        key(p, "Enter")
        note = "(document.querySelector('#chats-foot .rules-note') || {}).textContent || ''"
        until(p, note, "the refusal")
        assert "not the Messages password" in p.js(note) and in_sight(p, "#chats-foot .rules-note")
        focused(p, "chats-password")
        assert p.js("document.getElementById('chats-password').value") == ""
        assert p.js("document.getElementById('chats-list').scrollTop") == 900
        assert p.js(SUM) == "2 chosen · 1 to add, 1 to remove"
        assert ask(s.ticked()) == {"Family", "Tenure"}

        p.type_text("#chats-password", WORD)
        key(p, "Enter")
        until(p, said("src-imessage"), "what came of it, in the row")
        assert p.js(said("src-imessage")) == "Added: “100K MRR”. Removed: “Family”."
        focused(p, "choose-chats")
        assert not p.js(DLG) and in_sight(p, "#src-imessage .rules-note")
        assert ask(s.ticked()) == {"Tenure", "100K MRR"}
        assert "Sources and sorting" in p.js(
            "document.querySelector('.n-tabs').textContent"
        )  # the same tabs as before the press

        # fewer: no password is asked for
        choose(p)
        assert p.js(f"{SHOWN}.slice(0, 4)") == ["100K MRR", "Tenure", "Family", "Wealth Nexus AI"]
        tick(p, "Tenure")
        assert p.js(SUM) == "1 chosen · 1 to remove" and not in_sight(p, "#chats-password")
        p.click("#chats-go")
        until(p, f"({said('src-imessage')}).startsWith('Removed')", "removed")
        assert ask(s.ticked()) == {"100K MRR"}

    await on_stage(tmp_path, (1280, 800, False), play)


@pytest.mark.parametrize("size", [(1280, 800, False), (390, 844, True)])
async def test_unsaved_ticks_are_never_lost_silently(tmp_path, size):
    def play(p: Any, s: Stage, ask: Any) -> None:
        choose(p)
        key(p, "Escape")
        assert not p.js(DLG) and p.js(FOCUS) == "choose-chats"  # nothing changed: it just closes
        choose(p)
        tick(p, "Senior Trip 2025")
        key(p, "Escape")
        assert p.js(DLG) and in_sight(p, "#chats-stay") and p.js(FOCUS) == "chats-stay"
        key(p, "Escape")
        assert p.js(DLG) and not in_sight(p, "#chats-stay") and p.js(SUM) == "3 chosen · 1 to add"
        # he goes to another page without closing it, and comes back
        p.js("HubNav.go('/dashboard/work', 'push')")
        until(
            p,
            "location.pathname === '/dashboard/work' && !document.getElementById('board-root')",
            "Work",
        )
        p.js(f"HubNav.go('{PAGE}', 'push')")
        until(p, "!!document.getElementById('choose-chats')", "Settings")
        p.pump(0.5)
        choose(p)
        assert p.js(SUM) == "3 chosen · 1 to add" and in_sight(p, ".chats-back")
        p.click(".chats-head [data-close]")
        p.click("#chats-drop")
        assert not p.js(DLG)
        choose(p)
        assert p.js(SUM) == "2 chosen" and ask(s.ticked()) == {"Family", "Tenure"}

    await on_stage(tmp_path, size, play)


async def test_sources_are_repaired_left_and_taken_back(tmp_path):
    def play(p: Any, s: Stage, ask: Any) -> None:
        glance = p.js("document.querySelector('[data-qa=settings-glance]').innerText")
        assert "2 connected" in glance and "Check Business Gmail" in glance and "Check Google Drive" in glance  # fmt: skip
        # signed out: the steps, in its row; it connects by itself, but never under his hands
        p.click("#again-gmail-business")
        until(
            p,
            "!!document.querySelector('#src-gmail-business [data-qa=settings-signin]')",
            "the steps",
        )
        choose(p)
        tick(p, "The Fam")
        s.google["agent-hub-collect-gmail-business"].token = {"gmail": "g2"}
        p.pump(6)  # one round of the poll
        assert p.js(DLG) and p.js(SUM) == "3 chosen · 1 to add"
        p.click(".chats-head [data-close]")
        p.click("#chats-drop")
        until(p, said("src-gmail-business"), "connected by itself")
        assert "Signed in and connected" in p.js(said("src-gmail-business"))
        # a stored sign-in that does not work: the steps, and no false "connected"
        p.click("#again-drive")
        until(
            p,
            "!!document.querySelector('#src-drive [data-qa=settings-signin]')",
            "the steps for Drive",
        )
        assert "gmail" not in p.js("document.querySelector('#src-drive .n-cmd').textContent")
        assert not p.js("!!document.querySelector('#src-drive [data-poll]')")

        # Disconnect asks where something else stops with it; Escape is no; afterwards one press takes it back
        p.click("#more-gmail-personal")
        p.click("#off-gmail-personal")
        until(p, ASK, "the question")
        assert "Keep it" in p.js("document.activeElement.textContent")
        key(p, "Escape")
        assert not p.js(ASK) and p.js(FOCUS) == "more-gmail-personal"
        p.click("#more-gmail-personal")
        p.click("#off-gmail-personal")
        until(p, ASK, "the question again")
        p.click("#set-ask form button")
        until(p, said("src-gmail-personal"), "disconnected")
        assert "Also delete what was stored" in p.js("document.getElementById('src-gmail-personal').textContent")  # fmt: skip
        assert not p.js(ASK)
        p.click("#src-gmail-personal .set-ask [data-close]")
        assert "Also delete" not in p.js("document.getElementById('src-gmail-personal').innerText")
        p.click("#connect-gmail-personal")
        until(p, f"({said('src-gmail-personal')}).startsWith('Connected')", "connected again")

    await on_stage(tmp_path, (1280, 800, False), play, collect_gmail_mode="on")


async def test_sorting_days_and_a_hub_that_does_not_answer(tmp_path):
    def play(p: Any, s: Stage, ask: Any) -> None:
        p.click("#sort-shadow")
        until(p, said("sort-mode"), "refused")
        assert "choose the Claude account" in p.js(said("sort-mode"))
        focused(p, "sort-folder")
        p.select_option("#sort-folder", ".claude-b")  # saves by itself
        until(p, f"{said('sort-account')} === 'Saved.'", "saved")
        p.click("#sort-shadow")
        until(p, ASK, "the question")
        key(p, "Enter")
        until(p, f"{said('sort-mode')} === 'Sorting: trial.'", "on trial")
        focused(p, "sort-shadow")
        assert "Trial" in p.js("document.querySelector('.n-tabs').textContent")

        # two new passwords that differ are said before anything is sent: all three fields keep what he typed
        p.click("#more-imessage")
        p.click("[data-qa=chats-change] summary")
        for field, text in (
            ("#pw-old", "not the old one"),
            ("#pw-new", "the new one"),
            ("#pw-again", "the new two"),
        ):
            p.type_text(field, text)
        p.click("#pw-save")
        focused(p, "pw-again")
        assert p.js("document.getElementById('pw-old').value") == "not the old one"
        p.type_text("#pw-again", "x")
        p.js("document.getElementById('pw-again').select()")
        p.send("Input.insertText", text="the new one")
        p.click("#pw-save")
        until(p, said("src-imessage"), "refused by the helper")
        focused(p, "pw-old")
        assert "not the Messages password" in p.js(said("src-imessage"))

        assert not in_sight(p, "#keep-save")
        p.js("document.getElementById('keep-days').select()")
        p.send("Input.insertText", text="30")
        assert p.js("!document.getElementById('keep-less').hidden")
        key(p, "Enter")
        until(p, f"{said('keep')} === 'Saved: kept for 30 days.'", "kept")

        p.send("Network.emulateNetworkConditions", offline=True, latency=0, downloadThroughput=-1, uploadThroughput=-1)  # fmt: skip
        p.click("#sort-off")
        until(p, said("sort-mode") + ".includes('did not answer')", "said in the row")
        p.click("#choose-chats")
        until(p, "document.getElementById('chats-in').textContent.includes('could not be looked up')", "said in the dialog")  # fmt: skip
        p.send("Network.emulateNetworkConditions", offline=False, latency=0, downloadThroughput=-1, uploadThroughput=-1)  # fmt: skip
        p.click("#chats-in [data-again]")
        until(p, "!!document.getElementById('chats-list')", "the chats, the second time")
        p.pump(0.3)
        p.problems = [
            x for x in p.problems if "INTERNET_DISCONNECTED" not in x and "htmx:" not in x
        ]

    await on_stage(tmp_path, (1280, 800, False), play)


async def test_on_a_phone_all_fits_and_can_be_hit(tmp_path):
    def play(p: Any, s: Stage, ask: Any) -> None:
        # the tabs are one line; the open one is in sight, also the last one and after a press
        for path in ("/dashboard/board/about", "/dashboard/setup", PAGE):
            p.goto(s.base + path, 0.4)
            assert p.js(TAB), path
        p.click("#part-facts-shadow")
        until(p, said("part-facts"), "said")
        assert p.js(TAB) and p.js(WIDE) and p.js(SMALL) == []
        # three buttons: the name keeps its line
        p.click("#more-imessage")
        p.click("#off-imessage")
        until(p, said("src-imessage"), "disconnected")
        assert (
            p.js("document.querySelector('#src-imessage .set-name').getBoundingClientRect().height")
            < 30
        )
        assert p.js(WIDE) and p.js(SMALL) == []
        choose(p)
        assert p.js(FOCUS) != "chat-search"  # no keyboard over the list
        assert p.js(WIDE) and p.js(SMALL) == [] and in_sight(p, "#chats-go")
        rows = p.js("(() => { const b = document.getElementById('chats-list').getBoundingClientRect(); return [...document.querySelectorAll('#chats-list .set-chat')].filter(l => { const r = l.getBoundingClientRect(); return r.height && r.bottom <= b.bottom; }).length; })()")  # fmt: skip
        assert 7 <= rows <= 12
        tick(p, "The Fam")
        assert in_sight(p, "#chats-password") and in_sight(p, "#chats-go") and p.js(SMALL) == []
        p.size(390, 460, True)  # the keyboard is up
        p.pump(0.3)
        assert in_sight(p, "#chats-password") and in_sight(p, "#chats-go")

    await on_stage(tmp_path, (390, 844, True), play)
