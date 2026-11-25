"""TASK-191: the Chat tab (design C) and pinned chats: pin API (owner + CSRF), ordering, never auto-archived, the page and fragments."""

from __future__ import annotations

import pytest

from hub.console import chat, pins, retention, rooms_view
from tests.console.test_chat_retention import ROOT, world
from tests.console.test_console import HX, client, login
from tests.console.test_rooms_list import room

pytestmark = pytest.mark.asyncio


async def test_pin_and_unpin_are_owner_only_csrf_checked_ordered_and_audited(hub):
    await world(hub)
    c = await login(hub)
    assert (await c.post("/dashboard/chat/pin/dm-me")).status_code == 403  # no HX header: CSRF
    assert (await client(hub.app).post("/dashboard/chat/pin/dm-me", headers=HX)).status_code in (
        401,
        403,
    )
    tok = await hub.make("w9")
    assert (
        await client(hub.app, cookies={"hub_session": tok}).post(
            "/dashboard/chat/pin/dm-me", headers=HX
        )
    ).status_code in (401, 403)  # a non-owner agent session cannot pin
    assert (
        await c.post("/dashboard/chat/pin/nope", headers=HX, data={"on": "1"})
    ).status_code == 404
    for rid in ("dm-fresh", "dm-me", "dm-quiet"):
        r = await c.post(f"/dashboard/chat/pin/{rid}", headers=HX, data={"on": "1"})
        assert r.status_code == 204 and r.headers["hx-redirect"] == f"/dashboard/channels/{rid}"
    assert await pins.pinned_ids(hub.db, "ayman") == [
        "dm-fresh",
        "dm-me",
        "dm-quiet",
    ]  # oldest pin first
    await c.post(
        "/dashboard/chat/pin/dm-fresh", headers=HX, data={"on": "1"}
    )  # pinning again changes nothing
    assert await pins.pinned_ids(hub.db, "ayman") == ["dm-fresh", "dm-me", "dm-quiet"]
    await c.post("/dashboard/chat/pin/dm-me", headers=HX, data={"on": "0"})
    assert await pins.pinned_ids(hub.db, "ayman") == ["dm-fresh", "dm-quiet"]
    acts = [
        r["action"]
        for r in await hub.db.fetchall(
            "SELECT action FROM audit_log WHERE action LIKE 'console.chat.%' ORDER BY at"
        )
    ]
    assert acts == ["console.chat.pin"] * 3 + ["console.chat.unpin"]


async def test_bulk_bar_pins_and_unpins_and_a_pinned_chat_is_never_auto_archived(hub):
    await world(hub)
    c = await login(hub)
    assert "dm-me" in {
        r["id"] for r in (await retention.plan(hub.db, "ayman"))["archive"]
    }  # quiet for 10 days: would be filed
    r = await c.post(
        "/dashboard/channels/bulk", headers=HX, data={"action": "pin", "ids": ["dm-me", "dm-quiet"]}
    )
    assert r.status_code == 204 and await pins.pinned_ids(hub.db, "ayman") == ["dm-me", "dm-quiet"]
    plan = await retention.plan(hub.db, "ayman")
    assert {"dm-me", "dm-quiet"}.isdisjoint(
        {r["id"] for r in plan["archive"]}
    )  # never auto-archived
    await retention.run(hub.db, "system", "ayman", ROOT)
    v = {s["key"]: s for s in (await rooms_view.build(hub.db, "ayman"))["sections"]}
    assert "dm-me" in {r["id"] for r in v["agents"]["rows"]} and "dm-quiet" in {
        r["id"] for r in v["a2a"]["rows"]
    }
    assert (
        await c.post(
            "/dashboard/channels/bulk", headers=HX, data={"action": "unpin", "ids": ["dm-me"]}
        )
    ).status_code == 204
    assert await pins.pinned_ids(hub.db, "ayman") == ["dm-quiet"]
    assert "dm-me" in {
        r["id"] for r in (await retention.plan(hub.db, "ayman"))["archive"]
    }  # unpinned: the rule applies again


async def test_archiving_a_chat_by_hand_unpins_it_and_deleting_a_room_removes_its_pin(hub):
    await world(hub)
    c = await login(hub)
    await pins.set_pins(hub.db, "ayman", ["dm-me"], True)
    assert (await c.post("/dashboard/channels/dm-me/archive", headers=HX)).status_code == 204
    assert await pins.pinned_ids(hub.db, "ayman") == []
    await pins.set_pins(hub.db, "ayman", ["dm-fresh"], True)
    async with hub.db.write() as conn:
        await conn.execute("DELETE FROM messages WHERE room_id='dm-fresh'")
        await conn.execute("DELETE FROM members WHERE room_id='dm-fresh'")
        await conn.execute("DELETE FROM rooms WHERE id='dm-fresh'")
    assert await pins.pinned_ids(hub.db, "ayman") == []  # ON DELETE CASCADE


async def test_the_page_opens_on_the_most_recent_pinned_chat_with_tiles_and_the_collapsed_rows_in_order(
    hub,
):
    await world(hub)
    c = await login(hub)
    h = (await c.get("/dashboard/channels")).text
    assert (
        'class="pins"' not in h and 'data-landing="1"' in h and 'data-view="list"' in h
    )  # no pins: a list, opens the most recent chat
    await pins.set_pins(hub.db, "ayman", ["dm-me"], True)
    h = (await c.get("/dashboard/channels")).text
    assert (
        'class="pins"' in h and 'class="tile active"' in h and 'data-room="dm-me"' in h
    )  # opens the pinned chat
    assert "Pinned · " in h and ">Unpin<" in h and 'hx-vals=\'{"on":"0"}\'' in h
    folds = [h.index(t) for t in (">System channels<", ">Agent-to-Agent<", ">Archived<")]
    assert folds == sorted(folds)  # System channels above Agent-to-Agent above Archived
    assert "Agents talking to each other" not in h and "Agent-to-agent DMs" not in h
    assert 'class="cav t' in h and 'aria-label="Chats"' in h


async def test_a_deep_link_opens_that_room_the_pane_fragment_swaps_and_a_pin_button_toggles(hub):
    await world(hub)
    c = await login(hub)
    h = (await c.get("/dashboard/channels/dm-fresh")).text
    assert (
        'data-landing="0"' in h
        and 'data-view="pane"' in h
        and 'data-room="dm-fresh"' in h
        and ">Pin<" in h
    )
    assert (await c.get("/dashboard/channels/nope")).status_code == 404
    frag = (await c.get("/dashboard/chat/pane/dm-me")).text
    assert (
        'class="cp"' in frag
        and 'data-room="dm-me"' in frag
        and "<html" not in frag
        and 'id="post-form"' in frag
    )
    assert 'class="bubbles imsg dm"' in frag and "data-cp-back" in frag
    assert (await c.get("/dashboard/chat/pane/nope")).status_code == 404
    tok = await hub.make("w8")
    assert (
        await client(hub.app, cookies={"hub_session": tok}).get("/dashboard/chat/pane/dm-me")
    ).status_code in (401, 403)
    await pins.set_pins(hub.db, "ayman", ["dm-me"], True)
    assert "Pinned · " in (await c.get("/dashboard/chat/pane/dm-me")).text


async def test_tiles_show_at_most_nine_with_a_plus_n_and_working_comes_from_the_receipts(hub):
    await world(hub)
    for i in range(11):
        await room(
            hub, f"ch-{i}", ["ayman", "lead"], name=f"#chan-{i}", kind="channel", created_by="ayman"
        )
    ids = [f"ch-{i}" for i in range(11)]
    await pins.set_pins(hub.db, "ayman", ids, True)
    v = await chat.chat_view(hub.db, "ayman")
    assert (
        len(v["pinned"]) == 11 and len(v["tiles"]) == 8 and v["more"] == 3
    )  # 8 tiles + a "+3" tile
    h = (await (await login(hub)).get("/dashboard/channels")).text
    assert "+3" in h and "data-pins-more" in h and h.count('class="tile-extra"') == 3
    # a pinned DM shows "working…" while the agent works on the owner's last message (TASK-183)
    from tests.delivery.conftest import add_message

    await pins.set_pins(hub.db, "ayman", ["dm-me"], True)
    mid, seq = await add_message(hub, "ayman", room="dm-me", body="please look")
    async with hub.db.write() as conn:
        await conn.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id='dm-me' AND agent_id='lead'", (seq,)
        )
        await conn.execute(
            "INSERT INTO audit_log(id, at, agent_id, action) VALUES ('w1', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 'lead', 'mcp.send')"
        )
    h = (await (await login(hub)).get("/dashboard/channels")).text
    assert "working…" in h


async def test_a_pinned_chat_is_excluded_from_auto_archive_and_from_auto_delete(hub):
    from hub.console.retention import Cfg

    await world(hub)
    cfg = Cfg(auto_archive=True, archive_days=7, owner_rooms=True, auto_delete=True, delete_days=1)
    async with (
        hub.db.write() as c
    ):  # dm-quiet: archived by the owner long ago, so due for auto-delete
        await c.execute(
            "UPDATE rooms SET console_state='archived', console_state_by='owner', console_state_at='2020-01-01T00:00:00.000Z' WHERE id='dm-quiet'"
        )
    plan = await retention.plan(hub.db, "ayman", cfg=cfg)
    assert "dm-quiet" in {r["id"] for r in plan["delete"]} and "dm-me" in {
        r["id"] for r in plan["archive"]
    }
    await pins.set_pins(
        hub.db, "ayman", ["dm-quiet", "dm-me"], True
    )  # pinned AFTER it was archived: still safe
    plan = await retention.plan(hub.db, "ayman", cfg=cfg)
    assert "dm-quiet" not in {r["id"] for r in plan["delete"]}  # not auto-deleted
    assert "dm-me" not in {r["id"] for r in plan["archive"]}  # not auto-archived
    out = await retention.run(hub.db, "system", "ayman", ROOT, cfg=cfg)
    assert await hub.db.fetchone("SELECT 1 FROM rooms WHERE id='dm-quiet'")  # still there
    assert out["deleted"] == 0


async def _cursor(hub, room, agent="ayman"):
    return (
        await hub.db.fetchone(
            "SELECT last_read_seq AS s FROM members WHERE room_id=? AND agent_id=?", (room, agent)
        )
    )["s"]


async def test_the_landing_does_not_mark_the_default_chat_read_but_opening_it_does(hub):
    """TASK-191 review MUST 1: on a phone the landing shows only the list, so it must not send a Read receipt to the agent."""
    await world(hub)
    await pins.set_pins(hub.db, "ayman", ["dm-me"], True)
    async with hub.db.write() as conn:
        await conn.execute(
            "UPDATE members SET last_read_seq=0 WHERE room_id='dm-me' AND agent_id='ayman'"
        )
    c = await login(hub)
    h = (await c.get("/dashboard/channels")).text  # the landing opens dm-me by default
    assert 'data-room="dm-me"' in h and await _cursor(hub, "dm-me") == 0  # nothing read
    assert (await c.post("/dashboard/chat/read/dm-me")).status_code == 403  # CSRF
    assert (await client(hub.app).post("/dashboard/chat/read/dm-me", headers=HX)).status_code in (
        401,
        403,
    )
    assert (await c.post("/dashboard/chat/read/nope", headers=HX)).status_code == 404
    assert (
        await c.post("/dashboard/chat/read/dm-me", headers=HX)
    ).status_code == 204  # the client confirms it is on screen
    top = (await hub.db.fetchone("SELECT MAX(seq) AS s FROM messages WHERE room_id='dm-me'"))["s"]
    assert await _cursor(hub, "dm-me") == top
    async with hub.db.write() as conn:
        await conn.execute(
            "UPDATE members SET last_read_seq=0 WHERE room_id='dm-me' AND agent_id='ayman'"
        )
    await c.get("/dashboard/channels/dm-me")  # a deep link shows the conversation: read
    assert await _cursor(hub, "dm-me") == top
    async with hub.db.write() as conn:
        await conn.execute(
            "UPDATE members SET last_read_seq=0 WHERE room_id='dm-me' AND agent_id='ayman'"
        )
    await c.get("/dashboard/chat/pane/dm-me")  # a click on its row: read
    assert await _cursor(hub, "dm-me") == top
    assert 'data-landing="1"' in h


async def test_select_all_in_a_section_is_back_and_pinning_an_archived_chat_unarchives_it(hub):
    await world(hub)
    c = await login(hub)
    h = (await c.get("/dashboard/channels")).text
    assert h.count("rl-selall") >= 2 and 'aria-label="Select all in Agent-to-Agent"' in h
    assert 'aria-label="Select all in System channels"' not in h  # the feeds have no checkboxes
    await c.post("/dashboard/channels/dm-me/archive", headers=HX)
    assert "dm-me" in {
        r["id"]
        for r in {s["key"]: s for s in (await rooms_view.build(hub.db, "ayman"))["sections"]}[
            "archive"
        ]["rows"]
    }
    await c.post("/dashboard/chat/pin/dm-me", headers=HX, data={"on": "1"})
    v = await chat.chat_view(hub.db, "ayman")
    assert "dm-me" in {r["id"] for r in v["pinned"]}  # the tile shows: it was unarchived by pinning
    assert "dm-me" not in {r["id"] for f in v["folds"] if f["key"] == "archive" for r in f["rows"]}


async def test_the_pane_route_reads_one_room_not_the_whole_list(hub):
    await world(hub)
    v = await rooms_view.build(hub.db, "ayman", only="dm-me")
    assert [r["id"] for s in v["sections"] for r in s["rows"]] == ["dm-me"]
    assert (
        len([r for s in (await rooms_view.build(hub.db, "ayman"))["sections"] for r in s["rows"]])
        > 1
    )
