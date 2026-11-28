"""TASK-184: the redesigned Security page: status tiles, one access list, the pause switch, no inline styles, no secrets."""

from __future__ import annotations

import pytest

from hub.console import security
from tests.console.test_console import HX, fake_probe, login

pytestmark = pytest.mark.asyncio


def test_tiles_say_the_state_in_words():
    t = security.tiles(
        paused=True,
        exposure={"enabled": True, "ok": False, "ago": "1 m"},
        dod={"bad": 3},
        backup_age_s=40 * 3600,
        pending=2,
    )
    v = {x["key"]: (x["value"], x["state"]) for x in t}
    assert v["pause"] == ("Paused", "bad") and v["exposure"] == ("Failing", "bad")
    assert (
        v["health"] == ("3 failing", "bad")
        and v["backup"][1] == "warn"
        and v["requests"] == ("2", "warn")
    )
    ok = security.tiles(
        paused=False,
        exposure={"enabled": True, "ok": True, "ago": "1 m"},
        dod={"bad": 0},
        backup_age_s=3600,
        pending=None,
    )
    w = {x["key"]: (x["value"], x["state"]) for x in ok}
    assert w["pause"] == ("Running", "ok") and w["exposure"] == ("Nothing public", "ok")
    assert (
        w["health"] == ("All passing", "ok")
        and w["backup"][1] == "ok"
        and w["requests"] == ("Off", "off")
    )


def test_access_rows_merge_tokens_and_services_with_attention_first():
    toks = [
        {
            "id": "a",
            "name": "A",
            "kind": "claude_code",
            "tier": "local",
            "age": "1 d",
            "used": "never",
            "expires": "never",
            "flag": "",
        },
        {
            "id": "b",
            "name": "B",
            "kind": "sdk_worker",
            "tier": "local",
            "age": "100 d",
            "used": "1 h",
            "expires": "never",
            "flag": "rotate",
        },
    ]
    svc = [
        {
            "id": "s",
            "name": "S",
            "status": "idle",
            "seen": "2 m",
            "about": "does a thing",
            "token": {"age": "1 d", "expires": "in 9 d"},
        }
    ]
    rows = security.access_rows(toks, svc)
    assert (
        [r["id"] for r in rows] == ["b", "a", "s"]
        and rows[2]["service"]
        and rows[0]["flag"] == "rotate"
    )


async def test_page_has_tiles_sections_pause_switch_and_no_inline_style(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    c = await login(hub)
    html = (await c.get("/dashboard/security")).text
    for needle in (
        'class="wide sec-tiles"',
        'id="access"',
        'id="switches"',
        'id="health"',
        'id="audit-section"',
        'role="switch"',
        "Details",
    ):
        assert needle in html, needle
    assert (
        'style="' not in html and 'id="pause"' not in html and html.count('id="pause-tile"') == 1
    )  # the card is the one pause control
    assert html.count('hx-post="/dashboard/pause"') == 1


async def test_the_pause_switch_flips_the_card(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    r = await c.post("/dashboard/pause", headers={**HX, "HX-Target": "pause-tile"})
    assert r.status_code == 200 and "Paused" in r.text and 'id="pause-tile"' in r.text
    assert "hx-swap-oob" not in r.text  # there is no sidebar button left to refresh
    r = await c.post("/dashboard/resume", headers={**HX, "HX-Target": "pause-tile"})
    assert "Running" in r.text
    plain = await c.post(
        "/dashboard/pause", headers=HX
    )  # the classic dashboard's button gets its own fragment
    assert 'id="pause-tile"' not in plain.text and "PAUSED" in plain.text
