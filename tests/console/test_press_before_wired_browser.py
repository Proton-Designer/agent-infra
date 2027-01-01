"""PRESS-BEFORE-WIRED: a press on something htmx has not wired yet counts once it has, and never becomes the browser's own GET of
the page. Both gaps are forced every time: the redraw (a press made the moment the new row is in the page, before htmx's settle)
and the first load (htmx held back while the page already shows)."""

from __future__ import annotations

from typing import Any

import pytest

from tests.console.test_chat_follow import qa
from tests.console.test_settings_browser import on_stage, until

pytestmark = pytest.mark.serial  # a real browser

PAGE = "/dashboard/board/settings"
ON = "document.getElementById('part-facts-on')"
OPEN = "!!document.querySelector('dialog.set-dlg[open]')"
HERE = "window.__here === 1 && location.search === ''"


async def test_a_press_the_moment_a_redraw_lands_is_not_the_browsers(tmp_path):
    def play(p: Any, s: Any, ask: Any) -> None:
        p.goto(s.base + PAGE, 0.6)
        # the second press: on the NEW button, in the very swap that brought it, before htmx has wired it
        p.js(f"""window.__here = 1; window.__asked = 0;
            document.addEventListener('htmx:beforeRequest', e => {{ if (e.detail.requestConfig.verb === 'post') window.__asked++; }});
            document.addEventListener('htmx:afterSwap', function once() {{
              if (!{ON}) return; document.removeEventListener('htmx:afterSwap', once); {ON}.click(); }}); 1""")  # fmt: skip
        p.js(f"{ON}.click(); 1")
        until(p, "window.__asked === 2 || !window.__here", "the second press")
        p.pump(0.8)
        assert p.js(HERE), (p.js("location.search"), p.navigations[-1])
        assert p.js("window.__asked") == 2 and p.js(OPEN)  # it counted, and the question stands
        assert ask(s.db.fetchone("SELECT 1 FROM hub_state WHERE key='facts_mode'")) is None

    await on_stage(tmp_path, (1280, 800, False), play)


def load_without_htmx(p: Any, s: Any) -> str:
    """The page on the screen with htmx held back; the id that lets it through."""
    p.send("Network.setCacheDisabled", cacheDisabled=True)
    p.send("Fetch.enable", patterns=[{"urlPattern": "*htmx.min.js*", "requestStage": "Request"}])  # fmt: skip
    held: list[str] = []
    seen = p._event  # noqa: SLF001

    def event(m: dict) -> None:
        if m.get("method") == "Fetch.requestPaused":
            held.append(m["params"]["requestId"])
        seen(m)

    p._event = event  # noqa: SLF001
    p.mark_document()
    p.send("Page.navigate", url=s.base + PAGE)
    qa.wait_for(lambda: (p.js("0"), held)[1], 60, "htmx to be asked for", every=0.05)
    until(p, f"!!{ON}", "the button on the screen")
    return held[0]


async def test_a_press_before_the_page_is_wired_counts_once_it_is(tmp_path):
    def play(p: Any, s: Any, ask: Any) -> None:
        htmx = load_without_htmx(p, s)
        p.js(f"window.__here = 1; {ON}.click(); 1")  # the page shows, htmx is not there
        p.pump(0.5)
        assert p.js(HERE) and not p.js(OPEN), "it reloaded or answered without htmx"
        p.send("Fetch.continueRequest", requestId=htmx)
        p.send("Fetch.disable")
        until(p, OPEN, "the press made before the page was wired")
        assert p.js(HERE)
        assert ask(s.db.fetchone("SELECT 1 FROM hub_state WHERE key='facts_mode'")) is None

    await on_stage(tmp_path, (1280, 800, False), play)


async def test_a_second_press_as_soon_as_htmx_listens_does_not_make_two(tmp_path):
    def play(p: Any, s: Any, ask: Any) -> None:
        htmx = load_without_htmx(p, s)
        # the first press is held; the second lands the instant htmx has wired the form, before the guard looks again
        p.js(f"""window.__here = 1; window.__sent = 0; {ON}.click();
            document.addEventListener('submit', () => window.__sent++);
            document.addEventListener('htmx:afterProcessNode', function once(e) {{
              if (e.target !== {ON}.form) return;
              document.removeEventListener('htmx:afterProcessNode', once); {ON}.click(); }}); 1""")  # fmt: skip
        # the answer is held: a redraw would drop the held press by itself and hide a second one
        p.send("Fetch.enable", patterns=[{"urlPattern": "*/board/*", "requestStage": "Response"}])  # fmt: skip
        p.send("Fetch.continueRequest", requestId=htmx)
        p.pump(1.5)
        assert p.js("window.__sent") == 1, p.js("window.__sent")
        p.send("Fetch.disable")
        until(p, OPEN, "the second press")
        p.pump(0.8)
        assert p.js(HERE) and p.js("window.__sent") == 1, p.js(
            "window.__sent"
        )  # the second; the first is not replayed

    await on_stage(tmp_path, (1280, 800, False), play)
