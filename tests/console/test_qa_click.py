"""CONSOLE-QA-FLAKES: the QA's click is sent only when it would arrive (a drawer sliding in, a page not yet drawn, a cover)."""

from __future__ import annotations

import urllib.parse

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_soft_nav import browser, qa

pytestmark = pytest.mark.serial  # a real browser

PAGE = """<!doctype html><meta charset="utf-8"><style>
  #drawer { position:fixed; top:20px; right:0; width:300px; transform:translateX(100%); transition:transform .6s linear; }
  #drawer.open { transform:none; }
  #under, #cover { position:fixed; top:200px; left:20px; width:120px; height:40px; }
</style>
<div id="drawer"><input id="field"></div>
<button id="under">under</button><div id="cover"></div>
<details><summary>more</summary><button id="shut">shut away</button></details>"""


def test_a_click_waits_for_what_moves_and_refuses_what_is_covered_or_shut():
    exe = find_browser()
    if exe is None:
        pytest.skip("no browser")
    with browser(exe) as p:
        p.goto("data:text/html," + urllib.parse.quote(PAGE), 0.2)
        # the drawer starts to slide as the click is asked for: the text must still reach its field
        p.js("document.getElementById('drawer').classList.add('open')")
        p.type_text("#field", "QA team")
        assert p.js("document.getElementById('field').value") == "QA team"
        with pytest.raises(qa.QaError, match="would not arrive: DIV"):
            p.click("#under")
        with pytest.raises(qa.QaError, match="nothing to click"):
            p.click("#shut")


DELAYED = """<!doctype html><meta charset="utf-8"><style>
  #holder { animation:pulse 1s infinite alternate; } @keyframes pulse { to { opacity:.8; } }
  #late { position:fixed; top:40px; left:20px; width:120px; height:40px; transition:transform .2s linear .8s; }
  #late.go { transform:translateX(300px); }
</style><div id="holder"><button id="late">late</button></div>
<script>document.getElementById('late').addEventListener('click', e => { window.at = e.clientX; });</script>"""


def test_a_click_waits_out_a_transition_delay_and_not_an_endless_animation():
    exe = find_browser()
    if exe is None:
        pytest.skip("no browser")
    with browser(exe) as p:
        p.goto("data:text/html," + urllib.parse.quote(DELAYED), 0.2)
        # for 0.8 s the button holds still where it was and would take the click there; then it moves
        p.js("document.getElementById('late').classList.add('go')")
        p.click("#late")
        p.pump(0.2)
        assert p.js("window.at") > 320
