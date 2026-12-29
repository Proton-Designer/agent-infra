"""The first dashboard (/dashboard/classic) is gone. It opened a live stream of its own on every load, and a browser keeps only six
connections to one host: a few forgotten tabs froze the console. So every script takes its stream from the one shared helper
(static/live.js, `Live.stream`: one per address per page), and nothing that only the old page could do was lost."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_console import HX, client, fake_probe, login

HUB = Path(__file__).resolve().parents[2] / "hub"
WEB = HUB / "dashboard"

HELPER = "live.js"  # the only one that opens a stream
WRAPPER = "nav.js"  # lays itself round the browser's EventSource, so that leaving a screen ends its streams; opens none
# In a script or a page the bare name is enough: kept under another name or fetched as a member it opens a stream all the same.
OPENS = re.compile(r"EventSource\b|\bNativeES\b|\b(?:hx-sse|sse-connect)\b")
MAKES = re.compile(r"\bnew\s+[\w.$]+\(url|\bnew\s+win\.EventSource\(")


def opened(text: str) -> list[str]:
    return OPENS.findall(re.sub(r"/\*.*?\*/|(?<!:)//[^\n]*", "", text, flags=re.S))


def test_every_live_stream_comes_from_the_shared_helper():
    found = set()
    for path in [p for kind in ("*.js", "*.html") for p in HUB.rglob(kind)]:
        if "vendor" in path.parts or path.name.endswith(".min.js"):
            continue
        if opened(path.read_text(encoding="utf-8")):
            found.add(path.relative_to(HUB).as_posix())
    assert found == {f"dashboard/static/{HELPER}", f"dashboard/static/{WRAPPER}"}, (
        "take the stream from Live.stream(url, handlers) in static/live.js: a browser allows six connections to the hub"
    )
    for name in (HELPER, WRAPPER):  # each makes one, in one place
        made = MAKES.findall((WEB / "static" / name).read_text(encoding="utf-8"))
        assert len(made) == 1, (name, made)


@pytest.mark.parametrize(
    "bad",
    [
        'var es = new EventSource("/dashboard/stream");',
        "es = new window.EventSource(url)",
        "var ES = window.EventSource; new ES(url);",
        'new window["EventSource"](url)',
        '<div hx-ext="sse" sse-connect="/dashboard/stream">',
        'htmx.createEventSource("/x")',
    ],
)
def test_the_scan_sees_each_way_to_open_one(bad):
    assert opened(bad)


def test_the_scan_leaves_the_helper_and_a_comment_alone():
    assert not opened(
        'x = Live.stream(url, {}); /* an EventSource */ y = "https://x"; // EventSource'
    )


async def test_the_old_address_leads_to_the_new_pages_and_nothing_links_to_it(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    r = await c.get("/dashboard/classic")
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"
    # not signed in: the same, and Home asks for the sign-in
    out = client(hub.app)
    assert (await out.get("/dashboard/classic")).headers["location"] == "/dashboard"
    assert (await out.get("/dashboard")).headers["location"] == "/dashboard/login"
    # the browser keeps the `#`: Home's script passes it on to where the connections are
    assert "home.js" in (await c.get("/dashboard")).text
    assert "/dashboard/security#oauth-section" in (WEB / "static" / "home.js").read_text()
    hub.app.state.settings.public_oauth_enabled = True
    assert 'id="oauth-section"' in (await c.get("/dashboard/security")).text
    for path in [*(WEB / "templates").rglob("*.html"), *(WEB / "static").glob("*.js")]:
        assert "classic" not in path.read_text(encoding="utf-8"), path.name
    for name in ("dashboard.js", "channels.js"):
        assert (await c.get(f"/dashboard/static/{name}")).status_code == 404


async def test_an_app_that_waits_for_approval_is_linked_to_the_connections(hub, monkeypatch):
    from hub.console import service
    from hub.oauth import service as oauth

    async def waiting(_db):
        return [{"host": "claude.ai", "client_name": "Claude", "code": "1234", "registered": 0}]

    monkeypatch.setattr(oauth, "pending", waiting)
    hub.app.state.settings.public_oauth_enabled = True
    [item] = [x for x in await service.needs_you(hub.db, hub.app.state, "ayman") if x["kind"] == "oauth"]  # fmt: skip
    assert item["href"] == "/dashboard/security#oauth-section"


async def test_what_the_old_page_did_is_on_the_new_ones(hub):
    """Pause, sign out, connections, a cloud agent's address, agents by machine, every room, every message, every task."""
    hub.app.state.console_probe = fake_probe()
    hub.app.state.settings.public_oauth_enabled = True
    await hub.make("w1")
    c = await login(hub)
    security = (await c.get("/dashboard/security")).text
    assert 'hx-post="/dashboard/pause"' in security and 'hx-post="/dashboard/logout"' in security
    assert 'hx-get="/dashboard/fragments/oauth"' in security
    panel = (await c.get("/dashboard/fragments/oauth")).text
    assert 'id="oauth-panel"' in panel and "Connected" in panel
    assert (await c.post("/dashboard/oauth/nope/deny", headers=HX)).status_code == 200
    assert "w1" in (await c.get("/dashboard/fragments/agent-cards")).text
    assert "general" in (await c.get("/dashboard/channels")).text
    assert 'id="feed"' in (await c.get("/dashboard/activity")).text
    assert 'id="loose"' in (await c.get("/dashboard/work")).text


@pytest.mark.serial  # a real browser
def test_a_bookmark_of_the_connections_lands_on_them():
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    from tests.console.test_chat_follow import qa
    from tests.console.test_live_reconnect import READY_S, _live_page

    with _live_page(1280, 900, False) as x:
        for path, lands in (
            ("/dashboard/classic", "/dashboard"),
            ("/dashboard/classic#oauth-section", "/dashboard/security#oauth-section"),
        ):
            x.page.goto(x.base + path, 1.0)
            where = f"location.pathname + location.hash === '{lands}' && document.readyState === 'complete'"
            qa.until(x.page, where, f"{path} to lead to {lands}", READY_S)
