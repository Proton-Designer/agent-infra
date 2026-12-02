"""TASK-203 console: the MACHINES section of the left menu and its popover content, for any number of machines."""

from __future__ import annotations

import pytest

from tests.console.test_console import fake_probe, login
from tests.machines.test_machines import GIB, METRICS

pytestmark = pytest.mark.asyncio


async def test_rows_and_popover_for_several_machines(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    page = (await c.get("/dashboard/agents")).text
    assert 'class="machines"' in page and 'id="mpop"' in page and "machines.js" in page
    assert "Pause all sends" not in page  # nothing below the machines but search, theme, sign out
    h = (await c.get("/dashboard/fragments/machines")).text
    assert (
        h.count('data-machine="') == 2
        and "not connected" in h
        and "No supervisor has reported" in h
    )
    for host, extra in (
        ("mini", {"pressure": 2}),
        ("studio-1", {"pressure": 4, "top": [{"name": "<img src=x onerror=1>", "bytes": GIB}]}),
    ):
        r = await hub.client.put(
            f"/v1/machines/{host}/metrics",
            headers=hub.h(hub.admin),
            json={"metrics": {**METRICS, **extra}},
        )
        assert r.status_code == 200
    h = (await c.get("/dashboard/fragments/machines")).text
    assert h.count('data-machine="') == 3 and h.count("<template data-for=") == 3
    assert "Mac mini" in h and "MacBook" in h and "studio-1" in h
    assert "8/16 GB" in h and "mbar p2" in h and "mbar p4" in h
    assert (
        "Online · up 4 h 26 m" in h and "Apple M6 · 12 cores · 16 GB · macOS 27.2.1 · AC power" in h
    )
    assert (
        "BIGGEST" in h
        and "0.65 GB" in h
        and "118 / 228 GB" in h
        and "1 / 3 GB" in h
        and "5% · load 2.1" in h
    )
    assert "<img" not in h and "&lt;img src=x onerror=1&gt;" in h
    assert "style=" not in h and "Open machine details" in h
    async with hub.db.write() as w:
        await w.execute(
            "UPDATE machines SET last_report_at='2020-01-01T00:00:00.000Z' WHERE host='mini'"
        )
    h = (await c.get("/dashboard/fragments/machines")).text
    assert "mrow s-offline" in h and "Offline · last seen" in h


async def test_the_fragment_is_owner_only(hub):
    r = await hub.client.get("/dashboard/fragments/machines", headers=hub.h(hub.admin))
    assert r.status_code in (302, 303, 401, 403) or "MACHINES" not in r.text


async def test_an_overloaded_machine_is_red_on_its_row_and_the_popover_says_why(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    r = await hub.client.put(
        "/v1/machines/mini/metrics",
        headers=hub.h(hub.admin),
        json={
            "metrics": {
                **METRICS,
                "alert": "Load 147 on 12 cores for 5+ min. Busiest: <i>zsh</i> (ulm/e1) 100%.",
            }
        },
    )
    assert r.status_code == 200
    h = (await c.get("/dashboard/fragments/machines")).text
    assert (
        "mrow s-online overload" in h
        and "OVERLOADED" in h
        and 'role="alert"' in h
        and "Load 147 on 12 cores" in h
    )
    assert "<i>zsh</i>" not in h  # escaped
