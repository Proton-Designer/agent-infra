"""UI-SWEEP: no endless lists and no words far from their button, on every console page, in a real browser. Every stack of like
rows on a seeded hub is padded to 60 (tests/console/js/uncapped_lists.js): then it scrolls in a box of its own, or it is one of
FIXED below. A NEW list therefore fails here: give it `.n-scroll`, or name it in FIXED with why it cannot grow. A list with fewer
than two seeded rows is not seen."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

DETECT = (Path(__file__).parent / "js" / "uncapped_lists.js").read_text()
PAGES = [u for _n, u, *_ in qa.PAGES] + [
    f"/dashboard/{p}" for p in ("board/owners", "board/trial", "board/about", "brain/health", "dm", "chat/retention")
]  # fmt: skip
# "list > row" as the detector names them, by why they need no cap. Settings (/board/settings) is not swept here.
FIXED = {
    # menus, sidebars, toolbars and form fields: what is in them is written in the templates
    r"div\.(sheet|side-foot|cl-menu|filterbar|r-adds)\b.* > .*", r"form\b.* > (label|fieldset).*",
    # the cards a page is made of
    r"(main\.page|div\.bh|div\.side-col\S*|div\.sys-cols|div\.n-panel|div#bn-root\S*|div\.r-pane\S*) > .*",
    r"(div\.t-page\S*|section(\.\S+|\[\S+\])?) > (section|details|div#stats|div#health|div\.row).*",
    r"(div#board-root\S*|div#hx-panel\S*|div\.h-mainc|div#hx-root\S*) > section.*", r".* > div\.n-scroll", r"div#setup\S* > section.*",
    # About you: three boxes at most (known, offered, noticed), each scrolls in itself
    r"section\.r-card > div\.b-scroll.*", r"section\.wide > div\.card\.setup.*",
    # fixed sets: tiles, numbers, checks, services, settings, setup steps, policy lines
    r"(div\.t-stats|div\.wide\.sec-tiles|div#toggles\S*|div\.card\.setup|ol|dl\.t-pol) > .*",
    r"(ul#services\.sec-list|ul\.sec-checks|ul\.b-checks|ul\.r-chips|div\.sys-grp) > .*",
    r"details\[board-\S+\] > .*", r"details#setup-routes\S* > .*", r"div\.r-name > div\.r-sub",
    # inside one card
    r"(a\.t-card|button\.t-card|article\.\S+)\S* > div\.row.*",
    # the setup checklist and its commands: written in the code
    r"(div\.n-list > (details\.set-fold|div\.set-row)|details\.set-later > div\.set-row|div\.set-ask > div\.set-copy).*",
    # as many as his machines and accounts
    r"div(#agent-groups\S*|\.machines\S*) > .*", r"(div\.pm-rows|section\.pm\S*) > div\.pm-.*",
    # the page IS this list
    r"ul\.rl-list > li.*", r"div\.grid > article\.card\.agent-card.*", r"div\.t-lboard > section\.col.*",
}  # fmt: skip
SEEN = """(() => { const n = document.querySelector('[data-qa=board-said]'), i = document.getElementById('new-domain');
  if (!n || !i) return '';
  const a = n.getBoundingClientRect(), b = i.getBoundingClientRect();
  return JSON.stringify({note: a.top >= 0 && a.bottom <= innerHeight, near: Math.abs(b.top - a.bottom) < 160,
    typed: i.value, at: document.activeElement === i,
    open: document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2) === i}); })()"""


def test_no_endless_list_and_words_beside_the_button(monkeypatch) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    real = qa.clean_env
    monkeypatch.setattr(qa, "clean_env", lambda extra: real({**extra, "HUB_BOARD": "on"}))
    tmp = Path(tempfile.mkdtemp(prefix="lists-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        tokens = {
            a: qa.hub_cli(tmp, db, "agent", "create", a, "--kind", k, "--tier", t, *(["--machine", m] if m else []))
            for a, k, t, m in qa.AGENTS
        }  # fmt: skip
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        qa.seed(base, db, owner, tokens)
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        page.size(390, 844, True)
        qa.login(page, base, owner)
        endless = set()
        for url in PAGES:
            page.goto(base + url, 0.5)
            page.js("document.querySelectorAll('details').forEach(d => d.open = true)")
            for r in json.loads(page.js(DETECT)):
                name = f"{r['list']} > {r['row']}"
                if not r["capped"] and not any(re.fullmatch(p, name) for p in FIXED):
                    endless.add(f"{url}: {name}")
        assert not endless, "\n".join(sorted(endless))

        # a refusal from the form at the foot of a long page: seen, beside it, the words kept, the cursor back
        page.goto(base + "/dashboard/board/owners", 0.8)
        page.js("document.getElementById('new-domain').scrollIntoView({block: 'end'})")
        page.js(
            "document.getElementById('new-domain').value = 'Work'; document.getElementById('new-domain').focus()"
        )
        page.js("document.getElementById('new-domain').form.requestSubmit()")
        qa.until(page, f"{SEEN} !== ''", "the words")
        page.pump(0.3)
        assert json.loads(page.js(SEEN)) == {
            "note": True,
            "near": True,
            "typed": "Work",
            "at": True,
            "open": True,  # nothing lies over the field
        }

        # a refusal htmx would draw nowhere (a name longer than the hub takes: 422): said at the form, the words kept
        page.goto(base + "/dashboard/board/owners", 0.8)
        page.js(
            "const t = document.getElementById('new-domain'); t.removeAttribute('maxlength'); t.value = 'x'.repeat(5000); t.focus(); t.form.requestSubmit()"
        )
        qa.until(
            page, "!!document.querySelector('form [data-near], [data-near] + form')", "the refusal"
        )
        assert page.js("document.getElementById('new-domain').value.length") == 5000
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
