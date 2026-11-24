"""TASK-118: calm Needs-you (DM breakdown, test traffic, expired agents collapsed) and status pills that never clip."""

from __future__ import annotations

import json
import re

import pytest

from tests.console.test_console import HX, fake_probe, login

pytestmark = pytest.mark.asyncio


async def dm(hub, sender: str, n: int, *, make: bool = True) -> str:
    """n unread DMs from `sender` to ayman, inserted directly (a DM room + both memberships + the messages)."""
    if make:
        await hub.make(sender)
    lo, hi = sorted(("ayman", sender))
    room = f"dm:{lo}:{hi}"
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at) VALUES (?, NULL, 'dm', ?, '2026-01-01T00:00:00.000Z')",
            (room, sender),
        )
        for a in ("ayman", sender):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'member','2026-01-01T00:00:00.000Z')",
                (room, a),
            )
        for i in range(n):
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,'text',?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (f"01DM{sender[:6].upper():_<6}{i:016d}"[:26], room, sender, f"hi {i}"),
            )
    return room


async def unread(hub, room: str) -> int:
    r = await hub.db.fetchone(
        "SELECT COUNT(*) AS n FROM messages m JOIN members mb ON mb.room_id=m.room_id AND mb.agent_id='ayman' WHERE m.room_id=? AND m.seq > mb.last_read_seq AND m.sender_id != 'ayman'",
        (room,),
    )
    return r["n"]


async def test_unread_dms_are_broken_down_per_sender_with_links_and_test_traffic_collapsed(hub):
    hub.app.state.console_probe = fake_probe()
    real = await dm(hub, "spectre", 4)
    red = await dm(hub, "redteam", 31)
    val = await dm(hub, "val-x", 9)
    gone = await dm(hub, "oldsession", 3)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET revoked_at='2026-01-02T00:00:00.000Z' WHERE id='oldsession'"
        )
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/needs")).text
    assert "4 unread direct message(s): 4 spectre" in html  # the headline counts only real agents
    assert f'href="/dashboard/channels/{real}"' in html
    block = html.split('<details class="test-traffic">')[1]
    assert "test traffic: 43 unread from 3 senders" in block  # 31 + 9 + 3
    assert (
        all(f"/dashboard/channels/{r}" in block for r in (red, val, gone))
        and "Mark test traffic read" in block
    )
    assert "spectre" not in block  # a real agent is never inside the test group


async def test_mark_test_traffic_read_touches_only_test_senders_and_is_audited(hub):
    hub.app.state.console_probe = fake_probe()
    real = await dm(hub, "spectre", 4)
    red = await dm(hub, "redteam", 5)
    c = await login(hub)
    assert (
        await c.post("/dashboard/needs/dm/mark-test-read")
    ).status_code == 403  # csrf (no HX header)
    assert await unread(hub, red) == 5
    r = await c.post("/dashboard/needs/dm/mark-test-read", headers=HX)
    assert r.status_code == 200 and "test traffic" not in r.text
    assert (
        await unread(hub, red) == 0 and await unread(hub, real) == 4
    )  # the real agent's DMs stay unread
    row = await hub.db.fetchone(
        "SELECT detail FROM audit_log WHERE action='console.mark_test_read'"
    )
    assert json.loads(row["detail"])["rooms"] == 1


async def test_all_test_traffic_says_so(hub):
    hub.app.state.console_probe = fake_probe()
    await dm(hub, "redteam", 2)
    html = (await (await login(hub)).get("/dashboard/fragments/needs")).text
    assert "2 unread direct message(s), all from test traffic" in html


async def _ops(hub, body: str, mid: str) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,'room-ops','system','system',?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (mid, body),
        )


async def test_expired_session_agent_lines_collapse_into_one_item_and_one_seen_clears_them(hub):
    hub.app.state.console_probe = fake_probe()
    for i in range(3):
        await _ops(
            hub,
            f"agent cc-mini-agent-infra-{i}00{i} left (expired)",
            f"01OPSEXPIRED00000000000{i:03d}",
        )
    await _ops(hub, "Token rotation due: agent x", "01OPSOTHER000000000000000A")
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/needs")).text
    assert "3 expired session agents" in html and "left (expired)" not in html
    assert "Token rotation due" in html  # other alerts stay individual
    assert len(re.findall(r'name="ref" value="01OPSEXPIRED', html)) == 3
    form = html.split("3 expired session agents")[1].split("</form>")[0]
    refs = re.findall(r'name="ref" value="([^"]+)"', form)
    r = await c.post("/dashboard/ack", data={"kind": "ops_alert", "ref": refs}, headers=HX)
    assert "expired session agent" not in r.text and "Token rotation due" in r.text


async def test_status_pills_put_problems_first_and_the_rest_in_a_popover(hub):
    hub.app.state.console_probe = fake_probe(neo4j=True, **{"brain-indexer": True})
    c = await login(hub)
    bar = (await c.get("/dashboard/fragments/statusbar")).text
    # TASK-178: ONE pill, opening a grouped panel with plain labels (no chip soup, no codes)
    assert bar.count('class="sys-sum') == 1 and 'class="chip' not in bar
    for title in ("CORE SERVICES", "SAFETY", "BRIDGES", "AGENTS"):
        assert title in bar
    assert "Brain graph" in bar and "Hub (messaging)" in bar and "Last backup" in bar
