"""TASK-187: chat retention. Settings, real auto-archive (and reopen), auto-delete of archived chats, the hard delete, bulk actions with a
server-enforced confirm, the protected rooms, the sweep, and the Chat page fragments."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.console import retention, rooms_view
from hub.db.util import new_id
from tests.console.test_console import HX, login
from tests.console.test_rooms_list import agent, iso, room, say

pytestmark = pytest.mark.asyncio

ROOT = None  # no attachment files in most tests


async def audits(hub, action):
    return await hub.db.fetchall(
        "SELECT agent_id, target, detail FROM audit_log WHERE action=?", (action,)
    )


async def state_of(hub, rid):
    return await hub.db.fetchone(
        "SELECT console_state AS s, console_state_by AS by, console_state_at AS at FROM rooms WHERE id=?",
        (rid,),
    )


async def world(hub):
    await agent(hub, "lead", "claude_code", "Lead")
    await agent(hub, "w1", "claude_code", "W1")
    await agent(hub, "redteam", "sdk_worker")
    await room(hub, "dm-quiet", ["lead", "w1"], kind="dm")  # between agents, quiet
    await room(hub, "dm-fresh", ["lead", "w1"], kind="dm")
    await room(hub, "dm-rt", ["lead", "redteam"], kind="dm")  # a test agent
    await room(hub, "dm-me", ["ayman", "lead"], kind="dm")  # the owner is in it
    await say(hub, "dm-quiet", "lead", iso(10))
    await say(hub, "dm-fresh", "lead", iso(1))
    await say(hub, "dm-rt", "redteam", iso(1))
    await say(hub, "dm-me", "lead", iso(10))
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages)")


# ---- settings
async def test_defaults_and_validation(hub):
    cfg = await retention.load(hub.db)
    assert (
        cfg.auto_archive,
        cfg.archive_days,
        cfg.owner_rooms,
        cfg.auto_delete,
        cfg.delete_days,
    ) == (True, 7, True, False, 30)
    ok, err = retention.parse(
        {"archive_days": "14", "delete_days": "60", "auto_archive": "on", "auto_delete": "on"}
    )
    assert (
        ok
        and not err
        and (ok.archive_days, ok.delete_days, ok.owner_rooms, ok.auto_delete)
        == (14, 60, False, True)
    )
    for bad in (
        {"archive_days": "0", "delete_days": "30"},
        {"archive_days": "x", "delete_days": "30"},
        {"archive_days": "7", "delete_days": "0"},
        {"archive_days": "7", "delete_days": "99999"},
    ):
        assert retention.parse(bad)[0] is None
    await retention.save(hub.db, "ayman", ok)
    assert await retention.load(hub.db) == ok
    assert (await audits(hub, "console.chat_retention"))[0]["agent_id"] == "ayman"


async def test_settings_routes_are_owner_only_csrf_and_validated(hub):
    c = await login(hub)
    card = await c.get("/dashboard/chat/retention", headers=HX)
    assert card.status_code == 200 and "Chat retention" in card.text and "archive_days" in card.text
    assert (
        await c.post("/dashboard/chat/retention", data={"archive_days": "5", "delete_days": "9"})
    ).status_code == 403  # no HX header
    r = await c.post(
        "/dashboard/chat/retention", headers=HX, data={"archive_days": "0", "delete_days": "9"}
    )
    assert 'role="alert"' in r.text and (await retention.load(hub.db)).archive_days == 7
    r = await c.post(
        "/dashboard/chat/retention",
        headers=HX,
        data={"archive_days": "5", "delete_days": "9", "auto_delete": "on"},
    )
    assert "Saved" in r.text
    cfg = await retention.load(hub.db)
    assert (cfg.archive_days, cfg.delete_days, cfg.auto_delete, cfg.auto_archive) == (
        5,
        9,
        True,
        False,
    )
    anon = await (await hub_client(hub)).post(
        "/dashboard/chat/retention", headers=HX, data={"archive_days": "5", "delete_days": "9"}
    )
    assert anon.status_code in (401, 303, 403)


async def hub_client(hub):
    import httpx

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=hub.app, client=("127.0.0.1", 5555)),
        base_url="http://test",
    )


# ---- real auto-archive
async def test_the_sweep_writes_the_archive_state_and_the_days_are_configurable(hub):
    await world(hub)
    out = await retention.run(hub.db, "system", "ayman", ROOT)
    assert (
        out["archived"] == 3
    )  # dm-quiet (10 d > 7), dm-rt (test agent), dm-me (the owner switch is on and it is quiet)
    for rid in ("dm-quiet", "dm-rt", "dm-me"):
        st = await state_of(hub, rid)
        assert st["s"] == "archived" and st["by"] == "auto" and st["at"]
    assert (await state_of(hub, "dm-fresh"))["s"] is None
    assert (await retention.run(hub.db, "system", "ayman", ROOT))["archived"] == 0  # idempotent


async def test_the_days_and_the_two_switches(hub):
    await world(hub)
    cfg = retention.Cfg(auto_archive=True, archive_days=30, owner_rooms=False)
    p = await retention.plan(hub.db, "ayman", cfg=cfg)
    assert {r["id"] for r in p["archive"]} == {
        "dm-rt"
    }  # 10 days is not quiet at 30; the owner's room is off; test agent still matches
    off = retention.Cfg(auto_archive=False, archive_days=7, owner_rooms=True)
    p = await retention.plan(hub.db, "ayman", cfg=off)
    assert (
        {r["id"] for r in p["archive"]}
        == {
            "dm-me",
            "dm-rt",
        }
    )  # TASK-192: dm-rt is a TEST room (only the red-team identity posted): filed away whatever the switches say


async def test_never_archived_by_a_rule_the_feeds_or_a_running_teams_room(hub):
    await world(hub)
    await room(hub, "team-room", ["lead", "w1"], name="team-x")
    await say(hub, "team-room", "lead", iso(60))
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE rooms SET created_at=? WHERE id IN ('room-ops','room-general')", (iso(90),)
        )
        await c.execute(
            "INSERT INTO teams(id, name, host, status, room_id, created_at, updated_at) VALUES ('t1','X','mini','running','team-room',?,?)",
            (iso(60), iso(60)),
        )
    await retention.run(hub.db, "system", "ayman", ROOT)
    for rid in ("room-ops", "room-general", "team-room"):
        assert (await state_of(hub, rid))["s"] is None, rid
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='archived' WHERE id='t1'")
    await retention.run(hub.db, "system", "ayman", ROOT)
    assert (await state_of(hub, "team-room"))[
        "s"
    ] == "archived"  # once the team is archived the room follows the rules


async def test_a_new_message_reopens_an_auto_archived_chat_but_not_one_the_owner_archived(hub):
    await world(hub)
    await retention.run(hub.db, "system", "ayman", ROOT)
    await rooms_view.set_state(hub.db, "ayman", "dm-fresh", "archived")  # the owner's own choice
    # strictly AFTER the archive stamp (a message in the same millisecond as console_state_at made this test flaky): a minute ahead
    await say(hub, "dm-quiet", "lead", iso(days=-0.0007))
    await say(hub, "dm-fresh", "lead", iso(days=-0.0007))
    v = {
        r["id"]: r for s in (await rooms_view.build(hub.db, "ayman"))["sections"] for r in s["rows"]
    }
    assert v["dm-quiet"]["reopened"] and v["dm-quiet"]["note"] == "Reopened by a new message"
    assert not v["dm-fresh"]["reopened"] and v["dm-fresh"]["state"] == "archived"
    out = await retention.run(hub.db, "system", "ayman", ROOT)
    assert out["reopened"] == 1
    assert (await state_of(hub, "dm-quiet"))["s"] is None and (await state_of(hub, "dm-fresh"))[
        "s"
    ] == "archived"


# ---- the hard delete
async def test_delete_removes_the_chat_for_good_and_audits_counts_only(hub, tmp_path):
    await world(hub)
    mid = new_id()
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?, 'dm-quiet', 'w1', 'text', 'SECRET-BODY', ?)",
            (mid, iso(5)),
        )
        await c.execute(
            "INSERT INTO message_reactions(message_id, agent_id, emoji, created_at) VALUES (?, 'lead', '+', ?)",
            (mid, iso(5)),
        )
        await c.execute(
            "INSERT INTO attachments(id, room_id, uploader_id, message_id, name, mime, size, sha256, created_at) VALUES ('att1','dm-quiet','w1',?,'f.txt','text/plain',3,'x',?)",
            (mid, iso(5)),
        )
    d = tmp_path / "dm-quiet"
    d.mkdir()
    (d / "att1").write_text("abc")
    out = await retention.delete_rooms(hub.db, "ayman", ["dm-quiet"], tmp_path)
    assert out["deleted"] == ["dm-quiet"] and out["messages"] == 2
    for sql in (
        "SELECT 1 FROM rooms WHERE id='dm-quiet'",
        "SELECT 1 FROM messages WHERE room_id='dm-quiet'",
        "SELECT 1 FROM members WHERE room_id='dm-quiet'",
        "SELECT 1 FROM attachments WHERE room_id='dm-quiet'",
        "SELECT 1 FROM message_reactions",
        "SELECT 1 FROM receipt_events WHERE room_id='dm-quiet'",
    ):
        assert await hub.db.fetchone(sql) is None, sql
    assert not d.exists()
    assert await hub.db.fetchone(
        "SELECT 1 FROM messages WHERE room_id='dm-fresh'"
    )  # other chats untouched
    row = (await audits(hub, "console.room.delete"))[0]
    assert (
        row["target"] == "dm-quiet"
        and "SECRET-BODY" not in row["detail"]
        and '"messages": 2' in row["detail"]
    )


async def test_protected_rooms_cannot_be_deleted(hub):
    await world(hub)
    await room(hub, "team-room", ["lead"], name="team-x")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, room_id, created_at, updated_at) VALUES ('t1','X','mini','running','team-room',?,?)",
            (iso(1), iso(1)),
        )
    out = await retention.delete_rooms(
        hub.db,
        "ayman",
        [
            "room-ops",
            "room-general",
            "room-brain-updates",
            "room-brain-inbox",
            "room-selftest",
            "team-room",
            "dm-quiet",
        ],
        None,
    )
    assert out["deleted"] == ["dm-quiet"] and len(out["skipped"]) == 6
    for rid in ("room-ops", "room-general", "team-room"):
        assert await hub.db.fetchone("SELECT 1 FROM rooms WHERE id=?", (rid,))


async def test_auto_delete_only_when_on_and_only_after_the_days_in_the_archive(hub):
    await world(hub)
    await retention.run(hub.db, "system", "ayman", ROOT)  # archives dm-quiet, dm-rt, dm-me now
    now = datetime.now(UTC)
    assert (
        (await retention.run(hub.db, "system", "ayman", ROOT, now + timedelta(days=60)))["deleted"]
        == 1
    )  # auto-delete is OFF by default: only the TEST room dm-rt goes (TASK-192: 7 days in the archive, always)
    on = retention.Cfg(auto_delete=True, delete_days=30)
    assert (await retention.run(hub.db, "system", "ayman", ROOT, now + timedelta(days=10), on))[
        "deleted"
    ] == 0  # not 30 days in the archive yet
    out = await retention.run(hub.db, "system", "ayman", ROOT, now + timedelta(days=31), on)
    assert out["deleted"] == 2  # dm-quiet and dm-me (dm-rt went already)
    assert await hub.db.fetchone(
        "SELECT 1 FROM rooms WHERE id='dm-quiet'"
    ) is None and await hub.db.fetchone("SELECT 1 FROM rooms WHERE id='dm-fresh'")
    assert {a["agent_id"] for a in await audits(hub, "console.room.delete")} == {"system"}
    assert '"by": "auto"' in (await audits(hub, "console.room.delete"))[0]["detail"]


async def test_dry_run_changes_nothing_and_counts_what_would_happen(hub):
    await world(hub)
    c = await login(hub)
    r = await c.post("/dashboard/chat/retention/preview", headers=HX)
    assert "archive 3" in r.text and "delete 0" in r.text and 'name="ct"' in r.text
    assert (await state_of(hub, "dm-quiet"))["s"] is None
    ct = r.text.split('name="ct" value="')[1].split('"')[0]
    bad = await c.post("/dashboard/chat/retention/run", headers=HX, data={"ct": "forged"})
    assert "Preview first" in bad.text and (await state_of(hub, "dm-quiet"))["s"] is None
    ok = await c.post("/dashboard/chat/retention/run", headers=HX, data={"ct": ct})
    assert "3 archived" in ok.text and (await state_of(hub, "dm-quiet"))["s"] == "archived"
    again = await c.post(
        "/dashboard/chat/retention/run", headers=HX, data={"ct": ct}
    )  # the token is single use
    assert "Preview first" in again.text


# ---- bulk and the confirm
async def test_bulk_archive_and_unarchive_are_immediate_and_audited(hub):
    await world(hub)
    c = await login(hub)
    r = await c.post(
        "/dashboard/channels/bulk",
        headers=HX,
        data={"action": "archive", "ids": ["dm-fresh", "dm-me"]},
    )
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/dashboard/channels"
    assert (await state_of(hub, "dm-fresh"))["s"] == "archived" and (
        await state_of(hub, "dm-fresh")
    )["by"] == "owner"
    r = await c.post(
        "/dashboard/channels/bulk", headers=HX, data={"action": "unarchive", "ids": ["dm-fresh"]}
    )
    assert r.status_code == 204 and (await state_of(hub, "dm-fresh"))["s"] == "visible"
    assert len(await audits(hub, "console.room.archive")) == 2
    await c.post(
        "/dashboard/channels/bulk", headers=HX, data={"action": "archive", "ids": ["room-ops"]}
    )
    assert (await state_of(hub, "room-ops"))["s"] is None  # a feed is not filed away by hand either


async def test_bulk_delete_is_two_step_enforced_by_the_server(hub):
    await world(hub)
    c = await login(hub)
    data = {"action": "delete", "ids": ["dm-quiet", "dm-me", "room-ops"]}
    assert (await c.post("/dashboard/channels/bulk", data=data)).status_code == 403  # CSRF
    step1 = await c.post("/dashboard/channels/bulk", headers=HX, data=data)
    assert (
        step1.status_code == 200 and "Delete 2 chats?" in step1.text and "2 messages" in step1.text
    )
    assert (
        "a system feed" in step1.text and "with you" in step1.text
    )  # the protected one is named; the DM with the owner is warned about
    assert await hub.db.fetchone("SELECT 1 FROM rooms WHERE id='dm-quiet'")
    forged = await c.post(
        "/dashboard/channels/bulk", headers=HX, data={**data, "confirm": "yes", "ct": "x"}
    )
    assert (
        forged.status_code == 200
        and "Delete 2 chats?" in forged.text
        and await hub.db.fetchone("SELECT 1 FROM rooms WHERE id='dm-quiet'")
    )
    ct = step1.text.split('name="ct" value="')[1].split('"')[0]
    other = await c.post(
        "/dashboard/channels/bulk",
        headers=HX,
        data={"action": "delete", "ids": ["dm-fresh"], "confirm": "yes", "ct": ct},
    )  # a token for another selection
    assert (
        await hub.db.fetchone("SELECT 1 FROM rooms WHERE id='dm-fresh'")
        and "Delete 1 chat?" in other.text
    )
    done = await c.post(
        "/dashboard/channels/bulk",
        headers=HX,
        data={**data, "ids": ["dm-quiet", "dm-me"], "confirm": "yes", "ct": ct},
    )
    assert done.status_code == 204 and done.headers["hx-redirect"] == "/dashboard/channels"
    assert await hub.db.fetchone(
        "SELECT 1 FROM rooms WHERE id IN ('dm-quiet','dm-me')"
    ) is None and await hub.db.fetchone("SELECT 1 FROM rooms WHERE id='room-ops'")
    replay = await c.post(
        "/dashboard/channels/bulk",
        headers=HX,
        data={**data, "ids": ["dm-quiet", "dm-me"], "confirm": "yes", "ct": ct},
    )
    assert replay.status_code != 204


# ---- the page
async def test_page_has_collapsed_a2a_checkboxes_bar_and_the_dialog(hub):
    await world(hub)
    await retention.run(hub.db, "system", "ayman", ROOT)
    c = await login(hub)
    html = (await c.get("/dashboard/channels")).text
    for fold in ("a2a", "archive"):  # a closed fold's rows are fetched when needed: they are part of the page
        html += (await c.get(f"/dashboard/chat/fold/{fold}")).text
    a2a = html[html.index('<details class="rl-sec rl-fold cfold rl-a2a"') :].split(">", 1)[0]
    assert "open" not in a2a.split()
    for needle in (
        'class="rl-check"',
        'id="rl-bar"',
        'id="rl-dlg"',
        "rl-selall",
        "/dashboard/chat/retention",
        "Reopened by a new message" if False else "rl-b-delete",
    ):
        assert needle in html, needle
    assert 'style="' not in html
    assert (
        html.count('role="menuitem" class="danger"') >= 1
    )  # Delete on archived rows, in the row menu next to Unarchive
    sys_row = next(x for x in html.split('<li class="rl-row') if "#ops" in x)
    assert "rl-check" not in sys_row  # the feeds have no checkbox
