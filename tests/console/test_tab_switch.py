"""CONSOLE-TAB-GLITCH: what keeps a tab switch on the phone still and quick: files kept by content hash and sent compressed, page
styles in the head, first content in the page (no skeleton then swap), the theme set before paint."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from hub.dashboard import assets
from tests.console.browser_page import find_browser, run_page
from tests.console.test_console import fake_probe, login

pytestmark = pytest.mark.serial  # a real browser

TEMPLATES = Path(assets.__file__).parent / "templates"
PAGES = (
    "/dashboard",
    "/dashboard/work",
    "/dashboard/agents",
    "/dashboard/channels",
    "/dashboard/rules",
)


async def owner(hub):
    hub.app.state.console_probe = fake_probe()
    return await login(hub)


async def test_every_page_links_its_files_by_content_hash(hub):
    c = await owner(hub)
    for path in PAGES:
        h = (await c.get(path)).text
        links = re.findall(r'(?:src|href)="(/dashboard/static/[^"]+)"', h)
        assert links, path
        for link in links:
            name, _, v = link.removeprefix("/dashboard/static/").partition("?v=")
            assert v == assets.version(assets.STATIC / name), (path, link)


@pytest.mark.guard
def test_no_template_links_a_static_file_without_its_hash():
    bare = [p.name for p in TEMPLATES.rglob("*.html") if '"/dashboard/static/' in p.read_text()]
    assert bare == []


async def test_a_file_asked_for_by_its_current_hash_is_kept_and_compressed(hub):
    c = await owner(hub)
    r = await c.get(assets.asset("os.css"), headers={"Accept-Encoding": "gzip"})
    assert r.headers["cache-control"] == assets.FOREVER and r.headers["content-encoding"] == "gzip"
    assert r.text == (assets.STATIC / "os.css").read_text()
    # an old page's hash after a deploy, or no hash: asked about every time, never pinned
    for url in ("/dashboard/static/os.css?v=000000000000", "/dashboard/static/os.css"):
        assert (await c.get(url)).headers["cache-control"] == "no-cache", url


def test_the_hash_follows_the_content(tmp_path):
    f = tmp_path / "x.css"
    f.write_text("a{}")
    first = assets.version(f)
    f.write_text("a{color:red}")
    assert assets.version(f) != first


@pytest.mark.guard
def test_page_stylesheets_are_in_the_head():
    """A stylesheet at the end of the body drew Home unstyled for a moment on every visit."""
    for p in (TEMPLATES / "console").rglob("*.html"):
        s = p.read_text()
        if 'extends "console/base_console.html"' not in s:
            continue
        outside = re.sub(r"\{% block styles %\}.*?\{% endblock %\}", "", s, flags=re.S)
        assert 'rel="stylesheet"' not in outside, p.name
    base = (TEMPLATES / "console" / "base_console.html").read_text()
    assert base.index("{% block styles %}") < base.index("</head>")


def region(h: str, ident: str) -> str:
    """The opening tag of the element with this id."""
    got = re.search(rf'<[a-z]+[^>]*\bid="{ident}"[^>]*>', h)
    assert got, ident
    return got.group(0)


def trigger(tag: str) -> str:
    got = re.search(r'hx-trigger="([^"]*)"', tag)
    assert got, tag
    return got.group(1)


async def test_the_first_content_comes_with_the_page(hub):
    c = await owner(hub)
    for path, ids in (
        ("/dashboard", ("hm-brief-region", "hm-cards-region", "hm-reply")),
        ("/dashboard/work", ("health", "drows")),
    ):
        h = (await c.get(path)).text
        for ident in ids:
            assert "load" not in trigger(region(h, ident)), ident
    home = (await c.get("/dashboard")).text
    assert 'id="hm-brief"' in home and 'id="hm-cards"' in home and "hm-skel" not in home
    assert home.count('id="tab-needs"') == 1 and "hx-swap-oob" not in home
    pill = re.search(r'<div class="mode-host"[^>]*>', home)
    assert pill and "load" not in trigger(pill.group(0))


async def test_home_still_opens_when_its_first_content_cannot_be_built(hub, monkeypatch):
    from hub.console import home

    async def broken(*a, **kw):
        raise RuntimeError("no data")

    c = await owner(hub)
    monkeypatch.setattr(home, "build", broken)
    r = await c.get("/dashboard")
    assert r.status_code == 200 and "hm-skel" in r.text
    assert 'hx-trigger="load, refresh, every 30s"' in region(r.text, "hm-cards-region")


async def test_the_theme_and_the_hand_over_are_set_before_paint(hub):
    c = await owner(hub)
    css = (await c.get("/dashboard/static/os.css")).text
    assert "html { -webkit-text-size-adjust:100%; background:var(--bg); }" in css
    assert "@view-transition { navigation:auto; }" in css
    theme = (await c.get("/dashboard/static/os-theme.js")).text
    assert "meta[name=theme-color]" in theme and "meta[name=color-scheme]" in theme
    assert "data-steady" in (await c.get("/dashboard/agents")).text


def test_polls_swap_only_what_changed_in_a_browser() -> None:
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    res = run_page(b, Path(__file__).parent / "js" / "poll_test.html")
    assert res["n"] >= 17 and res["fails"] == [], res
