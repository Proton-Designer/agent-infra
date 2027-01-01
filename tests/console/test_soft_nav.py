"""CONSOLE-TAB-INSTANT: a tap on a tab swaps the content and keeps the page: the tab lights on the press, back and forward and
deep links work, the screen left behind leaves nothing running, a swapped-in screen's own scripts and live streams work, and a
lost login still lands on the login page. Pages go out compressed; the Setup tab never waits for its probe."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from tests.console.browser_page import find_browser, run_page
from tests.console.test_console import login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.serial  # a real browser

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("console_qa_nav", ROOT / "scripts" / "console_qa.py")
assert SPEC and SPEC.loader
qa = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = qa
SPEC.loader.exec_module(qa)

# put in before any script of the page: counts what is alive (live streams, timers, page-wide listeners)
COUNT = r"""
(() => {
  const live = window.__live = {streams: 0, timers: new Set(), listeners: {}};
  const ES = window.EventSource;
  window.EventSource = function (u, i) { const es = new ES(u, i); live.streams++; const close = es.close.bind(es); let open = true;
    es.close = () => { if (open) { open = false; live.streams--; } close(); }; return es; };
  window.EventSource.prototype = ES.prototype;
  const si = window.setInterval.bind(window), ci = window.clearInterval.bind(window);
  window.setInterval = (f, ms, ...a) => { const id = si(f, ms, ...a); live.timers.add(id); return id; };
  window.clearInterval = id => { live.timers.delete(id); ci(id); };
  const watch = (name, t) => { const add = t.addEventListener.bind(t), remove = t.removeEventListener.bind(t), all = live.listeners[name] = new Set();
    t.addEventListener = (type, fn, o) => { all.add(fn); add(type, fn, o); };
    t.removeEventListener = (type, fn, o) => { all.delete(fn); remove(type, fn, o); }; };
  watch('window', window); watch('document', document);
  new MutationObserver((_, me) => { if (document.body) { watch('body', document.body); me.disconnect(); } }).observe(document, {childList: true, subtree: true});
})();
"""
ALIVE = "[__live.streams, __live.timers.size, __live.listeners.window.size, __live.listeners.document.size, __live.listeners.body.size]"
TABS = (("Work", "/dashboard/work"), ("Chat", "/dashboard/channels"), ("Agents", "/dashboard/agents"), ("Home", "/dashboard"))  # fmt: skip
H1 = "document.querySelector('.top h1').textContent"


def until(p: Any, expr: str, what: str, timeout: float = 90.0) -> Any:
    end = time.monotonic() + timeout
    while True:
        got = p.js(expr)
        if got:
            return got
        assert time.monotonic() < end, f"timed out: {what} ({p.problems[-5:]}) page: {p.trail()}"
        p.pump(0.05)


def arrived(p: Any, label: str, url: str) -> None:
    until(p, f"location.pathname === '{url}' && {H1} === '{label}'", f"{label} to show")
    until(p, "document.readyState === 'complete'", "loaded")
    p.pump(0.7)  # the screen's scripts, its fragments and streams


def tab(p: Any, label: str, url: str) -> None:
    p.click(f'.tabbar a[href="{url}"]')
    arrived(p, label, url)


class Bounded(qa.Page):
    """A page whose scripts lock up (a pile of handlers left behind) answers nothing while network events keep coming: the
    plain client would wait for ever, this one fails after DEADLINE_S."""

    DEADLINE_S = (
        900.0  # a lock-up is caught by this; a busy machine (65 load on 12 cores) must not trip it
    )

    def __init__(self, port: int) -> None:
        self.end = time.monotonic() + self.DEADLINE_S
        super().__init__(port)

    def _event(self, m: dict[str, Any]) -> None:
        assert time.monotonic() < self.end, "the page stopped answering"
        super()._event(m)


@contextlib.contextmanager
def browser(exe: str):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        proc: subprocess.Popen[bytes] = qa.start_browser(
            exe, Path(tmp), 0
        )  # its own port: nobody else can take it
        try:
            port = qa.browser_port(Path(tmp), proc)
            yield Bounded(port)
        finally:
            qa.stop(proc)


def drive(exe: str, base: str, token: str, say: Any) -> None:
    with browser(exe) as p:
        p.origin = base
        p.size(390, 844, True)
        p.send("Page.addScriptToEvaluateOnNewDocument", source=COUNT)
        qa.login(p, base, token)
        p.js("window.__same = 1")

        # the tapped tab is lit by the press itself, before any click or answer
        at = p.js("(() => { const r = document.querySelector('.tabbar a[href=\"/dashboard/work\"]').getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()")  # fmt: skip
        p.send("Input.dispatchMouseEvent", type="mousePressed", x=at[0], y=at[1], button="left", clickCount=1)  # fmt: skip
        assert p.js("document.querySelector('.tabbar a.on').getAttribute('href')") == "/dashboard/work"  # fmt: skip
        assert p.js("location.pathname") == "/dashboard"
        p.send("Input.dispatchMouseEvent", type="mouseReleased", x=at[0], y=at[1], button="left", clickCount=1)  # fmt: skip
        arrived(p, "Work", "/dashboard/work")

        # three rounds of every tab: one document all along, and each screen holds the same things on every visit
        seen: dict[str, list[Any]] = {}
        for _ in range(3):
            for label, url in TABS[1:] + TABS[:1]:
                tab(p, label, url)
                seen.setdefault(label, []).append(p.js(ALIVE))
        assert p.js("window.__same") == 1, "a tab tap loaded a whole page"
        for label, counts in seen.items():
            assert counts[1] == counts[2], f"{label} piles up [streams, timers, window, document, body]: {counts}"  # fmt: skip
        assert p.js("document.querySelectorAll('link[rel=stylesheet][media=\"not all\"]').length") == 0  # fmt: skip

        # a screen's scripts run before htmx asks for anything, as on a full load: the remembered team filter goes with the
        # first request
        tab(p, "Home", "/dashboard")
        p.js("localStorage.setItem('loose.team', 'a-team'); performance.clearResourceTimings()")
        tab(p, "Work", "/dashboard/work")
        asked = p.js("performance.getEntriesByType('resource').map(e => e.name).filter(n => n.includes('/loose-tasks'))")  # fmt: skip
        assert asked and all("team=a-team" in x for x in asked), asked
        p.js("localStorage.removeItem('loose.team')")

        # the tab already showing, tapped again: no pile of history entries for Back to walk through
        entries = p.js("history.length")
        for _ in range(2):
            tab(p, "Work", "/dashboard/work")
        assert p.js("history.length") == entries

        # an htmx poller of the screen left stops with it
        tab(p, "Work", "/dashboard/work")
        p.js("""(() => { window.__polls = 0; document.body.addEventListener('htmx:beforeRequest', e => { if (e.detail.pathInfo.requestPath.endsWith('/online')) __polls++; });
          const d = document.createElement('div'); d.setAttribute('hx-get', '/dashboard/fragments/online'); d.setAttribute('hx-trigger', 'every 200ms');
          document.querySelector('main.page').appendChild(d); htmx.process(d); })()""")  # fmt: skip
        until(p, "window.__polls >= 2", "the added poller to poll")
        tab(p, "Agents", "/dashboard/agents")
        before = p.js("window.__polls")
        p.pump(1.0)
        assert p.js("window.__polls") == before

        # a swapped-in screen's own wiring works: the agent search filters
        p.js("(() => { const q = document.getElementById('agent-q'); q.value = 'no-such-agent'; q.dispatchEvent(new Event('input', {bubbles: true})); })()")  # fmt: skip
        assert p.js("document.getElementById('agent-count').textContent").startswith("0 of ")

        # and its live stream: a message arriving after a swap reaches the open chat list
        tab(p, "Chat", "/dashboard/channels")
        p.pump(1.0)
        say()
        until(p, "document.getElementById('rooms').textContent.includes('after the swap')", "the live message")  # fmt: skip

        # back and forward, still one document
        tab(p, "Work", "/dashboard/work")
        p.js("history.back()")
        arrived(p, "Chat", "/dashboard/channels")
        p.js("history.forward()")
        arrived(p, "Work", "/dashboard/work")
        assert p.js("window.__same") == 1
        assert p.js("document.querySelector('.tabbar a.on').getAttribute('href')") == "/dashboard/work"  # fmt: skip

        # the More sheet's screens too
        p.click('.tabbar button[data-act="more"]')
        p.pump(0.5)
        p.click('.sheet a[href="/dashboard/security"]')
        until(p, "location.pathname === '/dashboard/security' && !!document.getElementById('drawer')", "Security")  # fmt: skip
        assert p.js("window.__same") == 1 and not p.js("document.body.classList.contains('sheet-open')")  # fmt: skip

        # INPAGE-NAV: a link inside a screen (a Rules preset) is swapped like a tab: the URL and the detail change, the document stays,
        # and Back returns. Conditions only: the page is never waited on by time.
        p.click('.tabbar button[data-act="more"]')
        p.pump(0.5)
        p.click('.sheet a[href="/dashboard/rules"]')
        until(
            p,
            "location.pathname === '/dashboard/rules' && !!document.querySelector('a.r-navi')",
            "Rules",
        )
        before = p.js("location.search")
        other = p.js("(() => { const a = [...document.querySelectorAll('a.r-navi[href^=\"/dashboard/rules?item=\"]')].find(x => !x.hasAttribute('aria-current')); return a ? a.getAttribute('href') : ''; })()")  # fmt: skip
        assert other.startswith("/dashboard/rules?item="), other
        p.js("window.__same = 1")
        p.js(
            f"document.querySelector('a.r-navi[href=\"{other}\"]').click()"
        )  # a click event: at 390 px the preset list may sit off screen
        until(p, f"location.pathname + location.search === '{other}' && document.querySelector('a.r-navi[aria-current]').getAttribute('href') === '{other}'", "the preset's detail")  # fmt: skip
        assert p.js("window.__same") == 1, "an in-page link loaded a whole page"
        p.js("history.back()")
        until(p, f"location.search === '{before}' && !document.querySelector('a.r-navi[href=\"{other}\"][aria-current]')", "Back to the first preset")  # fmt: skip
        assert p.js("window.__same") == 1

        # INPAGE-NAV: what must load whole is left alone (files, htmx links, anything marked data-load="full" or around), a screen link is not
        p.js("""(() => { const m = document.querySelector('main.page'); window.__pd = {};
          const add = (id, html) => { const d = document.createElement('div'); d.innerHTML = html; d.firstChild.id = id; m.appendChild(d); };
          add('x-att', '<a href="/dashboard/attachments/abc">a file</a>'); add('x-dl', '<a href="/dashboard/work/directives/D1/files/F1">a file</a>');
          add('x-full', '<a href="/dashboard/work" data-load="full">whole</a>'); add('x-hx', '<a href="/dashboard/work" hx-get="/dashboard/work">htmx</a>');
          add('x-around', '<div data-load="full"><a href="/dashboard/work">around</a></div>'); add('x-screen', '<a href="/dashboard/agents?q=1">screen</a>');
          document.addEventListener('click', e => { const a = e.target.closest && e.target.closest('main.page a'); if (a) { window.__pd[a.id || a.closest('[id]').id] = e.defaultPrevented; e.preventDefault(); } });
        })()""")  # fmt: skip
        for sel in ("#x-att", "#x-dl", "#x-full", "#x-hx", "#x-around a", "#x-screen"):
            p.js(f"document.querySelector('{sel}').click()")
        got = p.js("window.__pd")
        assert [got[k] for k in ("x-att", "x-dl", "x-full", "x-hx", "x-around")] == [False] * 5, (
            got
        )  # left to load whole
        assert got["x-screen"] is True, got  # a screen link is taken by the soft navigation
        until(p, "location.pathname === '/dashboard/agents' && location.search === '?q=1'", "the screen link's page")  # fmt: skip
        assert p.js("window.__same") == 1

        # Brain has its own content policy: into it and out of it are whole loads
        p.click('.tabbar button[data-act="more"]')
        p.pump(0.5)
        p.click('.sheet a[href="/dashboard/brain"]')
        until(p, "location.pathname === '/dashboard/brain' && document.readyState === 'complete' && !window.__same", "Brain, whole")  # fmt: skip
        p.pump(1.5)  # a whole load fades in; a press during the fade lands on the page itself
        p.js("window.__same = 1")
        p.click('.tabbar a[href="/dashboard/work"]')
        until(p, "location.pathname === '/dashboard/work' && document.readyState === 'complete' && !window.__same", "out of Brain, whole")  # fmt: skip
        p.pump(1.5)
        p.js("window.__same = 1")
        p.problems.clear()  # the graph has no data source in a test hub

        # a deep link is an ordinary page
        p.goto(base + "/dashboard/agents", 0.5)
        assert p.js(H1) == "Agents" and p.js("window.__same || 0") == 0
        assert [x for x in p.problems if not x.startswith("http 404")] == []

        # the login is gone: the tap ends on the login page, as a full load did
        p.send("Network.clearBrowserCookies")
        p.click('.tabbar a[href="/dashboard/work"]')
        until(p, "location.pathname === '/dashboard/login'", "the login page")


async def test_tabs_swap_the_content_in_a_browser(live):
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    loop = asyncio.get_running_loop()
    h = live.hub
    await add_message(h, "ayman", body="before")

    def say() -> None:
        asyncio.run_coroutine_threadsafe(
            add_message(h, "ayman", body="after the swap", publish_to=["ayman"]), loop
        ).result(90)

    await asyncio.to_thread(drive, exe, live.base, h.admin, say)


def test_a_screen_script_can_take_its_own_listener_back():
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(exe, Path(__file__).parent / "js" / "nav_listeners_test.html")
    assert res == {"n": 4, "fails": []}


async def test_console_pages_go_out_compressed(hub):
    c = await login(hub)
    for path in ("/dashboard", "/dashboard/channels", "/dashboard/fragments/home"):
        async with c.stream("GET", path, headers={"Accept-Encoding": "gzip"}) as r:
            assert r.headers.get("content-encoding") == "gzip", path
            assert "Accept-Encoding" in r.headers.get("vary", "")
            raw = b"".join([x async for x in r.aiter_raw()])
        assert len(raw) == int(r.headers["content-length"])
        plain = await c.get(path, headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in plain.headers
        assert len(gzip.decompress(raw)) > 2 * len(raw), path


async def test_the_setup_page_is_not_held_by_its_probe(hub):
    from hub.console import setup

    release = asyncio.Event()

    async def slow():
        await release.wait()
        return {"ssh": "on", "vnc": "on", "sshd": 0}

    state = hub.app.state
    state.setup_probe = slow
    state._state.pop("setup_remote_state", None)
    # nothing known yet: a moment, then "unknown". The probe is never released here, so coming back at all proves the
    # page is not held by it; the wait is for the condition, not a budget sized for an idle machine
    assert await asyncio.wait_for(setup.remote_state(state, setup.PAGE_WAIT_S), 60) == {}
    # the probe is still running: the answer did not wait for it (a page held by its probe comes back only when the probe's own
    # time limit ends it). This is the condition, so it holds on an idle or a busy machine alike
    assert not state.setup_remote_state["task"].done()
    c = await login(hub)
    assert (await asyncio.wait_for(c.get("/dashboard/setup"), 60)).status_code == 200
    assert not state.setup_remote_state["task"].done()
    release.set()
    await state.setup_remote_state["task"]
    old = state.setup_remote_state["val"]
    assert old["ssh"] == "on"
    release.clear()
    state.setup_remote_state["at"] -= (
        setup.REMOTE_TTL_S + 1
    )  # stale: shown at once, refreshed behind
    assert await setup.remote_state(state, setup.PAGE_WAIT_S) == old
    assert not state.setup_remote_state["task"].done()
    release.set()
    await state.setup_remote_state["task"]


async def test_only_a_page_with_the_shared_content_policy_is_swapped_in(hub):
    c = await login(hub)
    policy = (await c.get("/dashboard")).headers["content-security-policy"]
    for path in ("work", "channels", "agents", "rules", "brain", "security", "setup", "activity"):
        r = await c.get(f"/dashboard/{path}")
        other = r.headers["content-security-policy"] != policy
        assert other == ('<meta name="own-load">' in r.text), path


@pytest.mark.guard
def test_no_screen_script_refuses_to_run_again():
    """nav.js takes a screen's listeners away when it is left and runs its scripts again on the next visit. A script that remembers
    "I ran already" is dead from the second visit on: New task then went out as a plain form and was refused (29 Dec 2026)."""
    once = re.compile(r"if\s*\(\s*window\.\w+\s*\)\s*\{?\s*return")
    static = ROOT / "hub/dashboard/static"
    # the shell's own files stay for the whole session: nav.js never runs them again
    base = (ROOT / "hub/dashboard/templates/console/base_console.html").read_text()
    shell = set(re.findall(r"""<script src="{{ asset\('([^']+)'\) }}"></script>""", base))
    found = [
        f.name for f in static.glob("*.js") if f.name not in shell and once.search(f.read_text())
    ]
    assert found == []


@pytest.mark.guard
def test_every_screen_file_is_warmed():
    """nav.js fetches these when idle; a page file missing from the list costs that screen's first visit a round trip."""
    templates = ROOT / "hub" / "dashboard" / "templates" / "console"
    base = (templates / "base_console.html").read_text()
    warmed = set(json.dumps(base.split('{% for f in "')[1].split('".split()')[0]).strip('"').split())  # fmt: skip
    used: set[str] = set()
    for p in templates.rglob("*.html"):
        s = p.read_text()
        if 'extends "console/base_console.html"' in s:
            used |= {
                n
                for block in re.findall(
                    r"\{% block (?:styles|scripts) %\}(.*?)\{% endblock", s, re.S
                )  # fmt: skip
                for n in re.findall(r"asset\('([^']+)'\)", block)
            }
    assert used and sorted(n for n in used - warmed if not n.startswith(("vendor/", "brain-viz"))) == []  # fmt: skip
