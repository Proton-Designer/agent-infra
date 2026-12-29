"""AGENTS-FOLD: each machine on the Agents page is a group that arrives closed, says how it is in one line, and stays as the
viewer left it."""

from __future__ import annotations

import asyncio
import re

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_agents import agents_page, seed
from tests.console.test_soft_nav import browser, qa

pytestmark = pytest.mark.serial  # a real browser


def heads(html: str) -> dict[str, tuple[str, str]]:
    """machine -> (the summary's classes, its words)."""
    found = re.findall(
        r'<summary class="(dev-sum[^"]*)" data-qa="device-head" data-qa-id="([^"]+)">(.*?)</summary>',
        html,
        re.S,
    )
    return {
        name: (cls, " ".join(re.sub(r"<[^>]+>", " ", body).split())) for cls, name, body in found
    }


async def machines(hub):
    await seed(hub, "cc-mini-a", kind="claude_code", status="busy")
    await seed(hub, "cc-mini-b", kind="claude_code", status="idle")
    await seed(hub, "cc-mini-s", kind="claude_code", lifecycle="session")
    await seed(hub, "node-mini", kind="sdk_worker")
    await seed(hub, "mb-stuck", machine="macbook", kind="claude_code", status="blocked")


async def test_a_machine_with_only_a_session_is_not_0_agents(hub):
    """MACHINE-CLIENT: the client-only MacBook with one live session said "0 agents · 0 online · 1/1 sessions online"."""
    await seed(
        hub, "cc-macbook-tracking", machine="macbook", kind="claude_code", lifecycle="session"
    )
    c = await agents_page(hub)
    html = (await c.get("/dashboard/agents")).text
    said = heads(html)["MacBook"][1]
    assert said.startswith("MacBook 1 agent (1 session) · 1 online · 0 busy"), said
    assert "0 agents" not in said and "sessions online" not in said


async def test_the_closed_head_tells_how_the_machine_is(hub):
    await machines(hub)
    c = await agents_page(hub)
    html = (await c.get("/dashboard/agents")).text
    assert '<details class="device"' in html and not re.search(
        r'<details class="device"[^>]*\bopen', html
    )
    got = heads(html)
    cls, said = got["Mac Mini"]
    assert said.startswith("Mac Mini 3 agents (1 session) · 3 online · 1 busy")  # one count
    assert "hub-node idle" in said and cls == "dev-sum" and "attention" not in said
    cls, said = got["MacBook"]
    assert said.startswith("MacBook 1 agent · 1 online · 0 busy 1 needs attention")
    assert "no hub-node" in said and cls == "dev-sum warn"
    assert heads((await c.get("/dashboard/fragments/agent-cards")).text).keys() == got.keys()


OPEN = "[...document.querySelectorAll('.device')].filter(d => d.open).map(d => d.dataset.device)"
REFRESH = "htmx.ajax('GET', '/dashboard/fragments/agent-cards', {target: '#agent-groups', swap: 'outerHTML'})"


def head(name):
    return f'[data-qa="device-head"][data-qa-id="{name}"]'


def key(p, key, code, vk, text=""):
    p.send(
        "Input.dispatchKeyEvent",
        type="keyDown",
        key=key,
        code=code,
        windowsVirtualKeyCode=vk,
        text=text,
    )
    p.send("Input.dispatchKeyEvent", type="keyUp", key=key, code=code, windowsVirtualKeyCode=vk)
    p.pump(0.2)


def refresh(p):
    p.js("document.getElementById('agent-groups').dataset.old = '1'")
    p.js(REFRESH)
    p.pump(0.8)
    assert p.js("!document.getElementById('agent-groups').dataset.old")


def search(p, text):
    p.js(
        f"(q => {{ q.value = {text!r}; q.dispatchEvent(new Event('input', {{bubbles: true}})); }})"
        "(document.getElementById('agent-q'))"
    )
    p.pump(0.2)


def drive(exe, base, token):
    with browser(exe) as p:
        p.origin = base
        p.size(1440, 900, False)
        qa.login(p, base, token)
        p.goto(base + "/dashboard/agents", 1.2)
        assert p.js(OPEN) == []
        assert not p.js("document.querySelector('.agent-card').checkVisibility()")
        p.click(head("Mac Mini"))
        assert p.js(OPEN) == ["Mac Mini"]
        refresh(p)  # the whole region replaced
        assert p.js(OPEN) == ["Mac Mini"]
        p.pump(5.5)  # and the page's own 5 s poll
        assert p.js(OPEN) == ["Mac Mini"]
        p.js(f"document.querySelector('{head('MacBook')}').focus()")
        key(p, "Enter", "Enter", 13, "\r")
        assert p.js(OPEN) == ["Mac Mini", "MacBook"]
        key(p, "Enter", "Enter", 13, "\r")
        assert p.js(OPEN) == ["Mac Mini"]

        # a search opens what it finds, for as long as it is typed; sessions too
        search(p, "mb-stuck")
        assert p.js(OPEN) == ["Mac Mini", "MacBook"]  # Mac Mini has no hit: hidden, left as it was
        assert p.js("document.querySelector('[data-name*=\"mb-stuck\"]').checkVisibility()")
        refresh(p)
        search(p, "mb-stuck")
        p.click(head("MacBook"))  # shut by hand while searching: stays shut
        refresh(p)
        assert "MacBook" not in p.js(OPEN)
        search(p, "cc-mini-s")
        assert p.js("document.querySelector('[data-name*=\"cc-mini-s\"]').checkVisibility()")
        search(p, "")
        assert p.js(OPEN) == [
            "Mac Mini"
        ]  # as it was: neither the search nor the press in it is remembered
        assert not p.js("document.querySelector('details.sessions').open")
        p.click('#agents-top .seg [data-f="offline"]')  # a filter hides, and opens nothing
        assert p.js(OPEN) == ["Mac Mini"]
        p.click('#agents-top .seg [data-f=""]')

        p.goto(base + "/dashboard/agents", 1.2)
        assert p.js(OPEN) == ["Mac Mini"]  # remembered over a reload

        # the page's own listeners (os.js: htmx:afterSwap, hub:patched) alone. teams.js also re-runs the filter when this
        # region is swapped, which hides their loss; a search box without listeners takes that route away
        p.js("(q => q.replaceWith(q.cloneNode(true)))(document.getElementById('agent-q'))")
        refresh(p)
        assert p.js(OPEN) == ["Mac Mini"]
        p.js("document.querySelector('.device').open = false")  # a patch that left it shut
        p.js("document.body.dispatchEvent(new CustomEvent('hub:patched'))")
        assert p.js(OPEN) == ["Mac Mini"]

        p.size(390, 844, True)
        p.goto(base + "/dashboard/agents", 1.2)
        assert p.js("document.documentElement.scrollWidth <= innerWidth")
        p.click(head("Mac Mini"))
        assert p.js(OPEN) == []
        refresh(p)
        assert p.js(OPEN) == []

        # no storage at all: the page still keeps what was opened, over its refreshes
        p.send(
            "Page.addScriptToEvaluateOnNewDocument",
            source="Storage.prototype.getItem = Storage.prototype.setItem = () => { throw new Error('blocked') };",
        )
        p.size(1440, 900, False)
        p.goto(base + "/dashboard/agents", 1.2)
        p.click(head("MacBook"))
        refresh(p)
        assert p.js(OPEN) == ["MacBook"]
        assert [x for x in p.problems if not x.startswith("http 404") and "blocked" not in x] == []


@pytest.mark.asyncio
async def test_closed_by_default_remembered_and_opened_by_a_search_in_a_browser(live):
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    await machines(live.hub)
    await asyncio.to_thread(drive, exe, live.base, live.hub.admin)
