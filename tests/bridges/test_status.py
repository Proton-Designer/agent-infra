"""status() dicts for the Control Center (TASK-047): useful numbers, never a secret."""

from __future__ import annotations

import json

import httpx
import pytest

from tests.bridges import test_email as em
from tests.bridges.test_slack_bridge import ring as hub_ring
from tests.bridges.test_slack_ring import XOXC, XOXD, ringer

pytestmark = pytest.mark.asyncio


def no_secrets(d: dict) -> None:
    s = json.dumps(d)
    for bad in (XOXC, XOXD, "xoxb-", "xoxc-", "xoxd-", "SECRET-BODY", em.SPECTRE, "/t", "/c"):
        assert bad not in s, bad


async def test_slack_bridge_and_ring_status(hub, tmp_path):
    bridge, slack, clock, web = await ringer(hub, tmp_path)
    st = await bridge.status()
    assert st["kind"] == "slack" and st["ring"]["session"] == "active"
    assert st["ring"]["rings_today"] == 0 and st["ring"]["last_ring"] is None
    await hub_ring(hub, bridge, body="SECRET-BODY one")
    clock.advance(2)
    await bridge.flush()
    st = await bridge.status()
    assert st["last_out"] is not None and st["queue_depth"] == 0
    assert st["ring"]["rings_today"] == 1 and st["ring"]["last_ring"] is not None
    assert st["ring"]["daily_cap"] == 48 and st["failures_24h"] == 0
    no_secrets(st)


async def test_ring_status_reports_an_expired_session_and_failures(hub, tmp_path):
    bridge, slack, clock, web = await ringer(hub, tmp_path)
    web.reply = [httpx.Response(200, json={"ok": False, "error": "invalid_auth"})]
    await hub_ring(hub, bridge, body="one")
    clock.advance(2)
    await bridge.flush()
    st = await bridge.status()
    assert st["ring"]["session"] == "expired"
    assert st["failures_24h"] >= 1 and st["last_failure"] is not None
    no_secrets(st)


async def test_email_bridge_status(hub):
    bridge, gm, clock = await em.setup(hub)
    st = await bridge.status()
    assert st["kind"] == "email" and st["queue_depth"] == 0 and st["last_out"] is None
    await em.ring(hub, bridge)
    st = await bridge.status()
    assert st["last_out"] is not None and st["awaiting_reply"] == 1
    no_secrets(st)
