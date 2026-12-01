"""MACHINE-CLIENT: a machine is connected when any of its agents is online, whatever reports it. A client-only Mac (no hub-node,
no supervisor) with a live Claude Code session says so, in the sidebar, the popover and the API."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from tests.console.test_console import fake_probe, login
from tests.machines.test_machines import METRICS, make, put

pytestmark = pytest.mark.asyncio


def iso(d: datetime) -> str:
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def beat(hub, agent_id: str, status: str = "idle", ago: timedelta = timedelta()):
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO presence(agent_id, status, heartbeat_at, connected) VALUES (?,?,?,0)"
            " ON CONFLICT(agent_id) DO UPDATE SET status=excluded.status, heartbeat_at=excluded.heartbeat_at, connected=0",
            (agent_id, status, iso(datetime.now(UTC) - ago)),
        )


async def row(hub, host: str = "macbook") -> dict:
    from hub.machines import service

    return {m["host"]: m for m in await service.list_machines(hub.db)}[host]


async def widget(hub) -> tuple[str, str]:
    """(the MACHINES rows, the popover of the MacBook)."""
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/machines")).text
    mine = html.split('<template data-for="macbook">')[1].split("</template>")[0]
    button = re.search(r'<button[^>]*data-machine="macbook".*?</button>', html, re.S)
    assert button
    return button.group(0), mine


async def test_a_client_only_machine_with_a_live_session_is_connected(hub):
    await make(hub, "cc-macbook-tracking", ["hub:read"], machine="macbook")
    await beat(hub, "cc-macbook-tracking")
    m = await row(hub)
    assert (m["state"], m["live"], m["sessions"], m["last_report_at"]) == ("client", 1, 1, None)
    rows, popover = await widget(hub)
    assert "mrow s-client" in rows and "connected" in rows and "not connected" not in rows
    assert "mbar" not in rows  # no memory to draw
    assert "Connected · client only · 1 session" in popover
    assert "No supervisor has reported" not in popover and "msplit" not in popover
    assert "Client only: no supervisor reports memory or CPU" in popover
    assert "<dt>Agents</dt><dd>1 session</dd>" in popover


async def test_the_words_follow_what_is_there(hub):
    await make(hub, "cc-mb-1", ["hub:read"], machine="macbook")
    await make(hub, "worker-mb", ["hub:read"], machine="macbook", kind="sdk_worker")
    await beat(hub, "cc-mb-1")
    await beat(hub, "worker-mb", "busy")
    _, popover = await widget(hub)
    assert "Connected · client only · 2 agents" in popover  # not all of them are sessions


async def test_a_supervisor_that_stopped_reporting_is_not_called_offline_while_agents_are_live(hub):
    await make(hub, "cc-mb-1", ["hub:read"], machine="macbook")
    await beat(hub, "cc-mb-1")
    assert (await put(hub, hub.h(hub.admin), host="macbook")).status_code == 200
    assert (await row(hub))["state"] == "online"
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE machines SET last_report_at='2020-01-01T00:00:00.000Z' WHERE host='macbook'"
        )
    assert (await row(hub))["state"] == "client"
    rows, popover = await widget(hub)
    assert "Connected · supervisor not reporting · 1 session" in popover
    assert "Its supervisor is not reporting." in popover


async def test_the_supervisor_view_is_kept_for_a_machine_that_has_one(hub):
    await make(hub, "cc-mb-1", ["hub:read"], machine="macbook")
    await beat(hub, "cc-mb-1")
    assert (await put(hub, hub.h(hub.admin), host="macbook", metrics=METRICS)).status_code == 200
    rows, popover = await widget(hub)
    assert "mrow s-online" in rows and "8/16 GB" in rows and "mbar" in rows
    assert "Online · up" in popover and "msplit" in popover and "Client only" not in popover


async def test_nothing_online_says_when_it_was_last_seen_and_never_seen_stays_not_connected(hub):
    rows, popover = await widget(hub)
    assert "mrow s-not_connected" in rows and "No supervisor has reported" in popover
    await make(hub, "cc-mb-1", ["hub:read"], machine="macbook")
    await beat(hub, "cc-mb-1", ago=timedelta(hours=3))  # it was here, not any more
    m = await row(hub)
    assert (m["state"], m["live"]) == ("offline", 0) and m["last_seen_at"]
    rows, popover = await widget(hub)
    assert "mrow s-offline" in rows and "offline" in rows
    assert "Offline · last seen 3 h ago" in popover and "msplit" not in popover
    assert "Nothing is reporting from this machine." in popover
