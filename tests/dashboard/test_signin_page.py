"""Where a visitor without a session lands: the PIN page when a PIN is set, and from there the page they wanted."""

from __future__ import annotations

import pytest

from hub.dashboard.router import safe_next
from hub.os import pin
from tests.dashboard.test_dashboard import _client

PIN = "482615"
PAGE = {"accept": "text/html,application/xhtml+xml"}  # what a browser says when it opens a page
NOT_OURS = (
    "https://evil.example/dashboard", "//evil.example", "/dashboard//..//..//x", "/dashboard/../os/login", "/dashboard/%2e%2e/x",
    "/dashboard/%2E%2E%2F", "/dashboardevil", "/dashboard@evil.example", "/dashboard\\evil", "/dashboard/\\evil", "/dashboard/%5Cevil",
    "/os/login", "/dashboard/login", "/dashboard/login/", "javascript:alert(1)", "/dashboard/x\r\nSet-Cookie: a=b", "/dashboard#x",
    "", "/", "/dashboard/" + "a" * 300,
)  # fmt: skip


@pytest.mark.parametrize("value", NOT_OURS)
def test_nothing_but_a_page_of_the_console_is_gone_on_to(value):
    assert safe_next(value) is None


def test_a_page_of_the_console_is():
    for value in ("/dashboard", "/dashboard/work", "/dashboard/channels/room-a?part=work&n=1", "/dashboard?x=%20y"):  # fmt: skip
        assert safe_next(value) == value


async def test_without_a_pin_all_is_as_before(hub):
    c = _client(hub.app)
    r = await c.get("/dashboard/work", headers=PAGE)
    assert r.status_code == 303 and r.headers["location"] == "/dashboard/login"
    assert "Use your PIN" not in (await c.get("/dashboard/login")).text


async def test_with_a_pin_the_page_asked_for_is_kept_and_reached(hub):
    await pin.set_pin(hub.db, PIN)
    c = _client(hub.app)
    r = await c.get("/dashboard", headers=PAGE)
    assert r.status_code == 303 and r.headers["location"] == "/os/login"
    r = await c.get("/dashboard/work?part=a&n=1", headers=PAGE)
    assert r.headers["location"] == "/os/login?next=/dashboard/work%3Fpart%3Da%26n%3D1"
    form = await c.get(r.headers["location"])
    assert 'name="next" value="/dashboard/work?part=a&amp;n=1"' in form.text
    wrong = await c.post("/os/login", data={"pin": "000000", "next": "/dashboard/work"})
    assert wrong.status_code == 401 and 'name="next" value="/dashboard/work"' in wrong.text
    r = await c.post("/os/login", data={"pin": PIN, "next": "/dashboard/work?part=a&n=1"})
    assert r.status_code == 303 and r.headers["location"] == "/dashboard/work?part=a&n=1"
    assert (await c.get("/dashboard/work", headers=PAGE)).status_code == 200
    # the token page stays where it was, and says there is a PIN
    assert "Use your PIN instead" in (await c.get("/dashboard/login")).text


@pytest.mark.parametrize("value", ["https://evil.example/", "//evil.example", "/dashboard/../os", "/v1/agents"])  # fmt: skip
async def test_the_pin_never_leads_anywhere_else(hub, value):
    await pin.set_pin(hub.db, PIN)
    c = _client(hub.app)
    assert 'name="next"' not in (await c.get("/os/login", params={"next": value})).text
    r = await c.post("/os/login", data={"pin": PIN, "next": value})
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"
