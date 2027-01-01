"""TASK-130: the Rooms and DMs list: sections, automatic + explicit Archive, readable names, sort, filter hooks, New DM picker."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.agents import alias
from hub.console import rooms_view
from hub.db.util import new_id
from tests.console.test_console import HX, client, login

pytestmark = pytest.mark.asyncio


DUET = "Duet (oauth-claude-ai-cb7f)"  # TASK-241b: an alias or name is shown with the verified id


def iso(days: float = 0, hours: float = 0) -> str:
    t = datetime.now(UTC) - timedelta(days=days, hours=hours)
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def agent(hub, id, kind="claude_app", display=None, revoked=False, expires=None):
    await hub.make(id)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET kind=?, display_name=?, revoked_at=?, expires_at=? WHERE id=?",
            (kind, display or id, iso() if revoked else None, expires, id),
        )


async def room(
    hub, rid, members, *, name=None, kind="group", created_by="ayman", state=None, created=None
):
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy, console_state)"
            " VALUES (?,?,?,?,?, 'all', 'admins', ?)",
            (rid, name, kind, created_by, created or iso(30), state),
        )
        for m in members:
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at, notify, last_read_seq) VALUES (?,?,'member',?,'all',0)",
                (rid, m, iso(30)),
            )


async def say(hub, rid, sender, at, body="x"):
    async with hub.db.write() as c:
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at) VALUES (?,?,?, 'text', ?, '[]', ?)",
            (new_id(), rid, sender, body, at),
        )
        return cur.lastrowid


async def read_all(hub, rid, who="ayman"):
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=(SELECT COALESCE(MAX(seq),0) FROM messages) WHERE room_id=? AND agent_id=?",
            (rid, who),
        )


def sections(view):
    return {s["key"]: s for s in view["sections"]}


def labels(sec):
    return [r["label"] for r in sec["rows"]]


async def world(hub):
    """A realistic mix: connectors, a lead, a librarian, test agents, an expired session; feeds, groups and DMs."""
    await agent(hub, "oauth-claude-ai-cb7f", "claude_app", "Claude")
    await alias.set_alias(hub.db, "cli", "duet", "oauth-claude-ai-cb7f")
    await agent(hub, "lead", "claude_code", "Lead")
    await agent(hub, "librarian", "claude_code")
    await agent(hub, "redteam", "sdk_worker")
    await agent(hub, "val-x", "gemini")
    await agent(hub, "cc-old", "claude_code", expires=iso(1))
    await agent(hub, "gone", "claude_code", revoked=True)
    await room(hub, "g-direct", ["ayman", "lead", "oauth-claude-ai-cb7f"], name="agents-direct")
    await room(hub, "dm-lib", ["ayman", "librarian"], kind="dm")
    await room(hub, "dm-duet", ["ayman", "oauth-claude-ai-cb7f"], kind="dm")
    await room(hub, "dm-a2a", ["lead", "oauth-claude-ai-cb7f"], kind="dm")
    await room(hub, "dm-rt", ["librarian", "redteam"], kind="dm")
    await room(hub, "dm-val", ["ayman", "val-x"], kind="dm")
    await room(hub, "dm-cc", ["ayman", "cc-old"], kind="dm")
    await room(hub, "dm-gone", ["lead", "gone"], kind="dm")
    await room(hub, "g-stale", ["ayman", "lead"], name="old-project")
    for rid, ago in (
        ("g-direct", 1),
        ("dm-lib", 2),
        ("dm-duet", 3),
        ("dm-a2a", 1),
        ("dm-rt", 1),
        ("dm-val", 1),
        ("dm-cc", 1),
        ("dm-gone", 1),
    ):
        await say(hub, rid, "lead" if rid != "dm-lib" else "librarian", iso(hours=ago))
    await say(hub, "g-stale", "lead", iso(days=9))
    for rid in ("g-direct", "dm-lib", "dm-duet", "g-stale", "dm-val", "dm-cc"):
        await read_all(hub, rid)


async def test_sections_names_and_archive_rules(hub):
    await world(hub)
    v = sections(await rooms_view.build(hub.db, "ayman"))
    assert [s for s in v] == ["agents", "system", "a2a", "archive"]
    # Agents: the group and the owner's DMs with live agents; humans read "You ↔ Duet" (alias), never the raw id
    assert set(labels(v["agents"])) == {
        "agents-direct",
        "You ↔ Librarian".replace("Librarian", "librarian"),
        f"You ↔ {DUET}",
    }
    # System: the four live feeds, pinned order, and an old feed is never filed away
    assert labels(
        v["system"]
    ) == [  # TASK-186: #announcements and #work-queue are archived (not listed at all)
        "#ops",
        "#brain-updates",
        "#brain-inbox",
        "#general",
    ]
    # Agent-to-agent: lead <-> duet (alias), live non-test agents only
    assert labels(v["a2a"]) == [f"Lead ↔ {DUET}"]
    # Archive: test agents, an expired session, a revoked member, and a group quiet for 9 days
    arch = {r["id"]: r["reason"] for r in v["archive"]["rows"]}
    assert arch == {
        "dm-rt": "test agent", "dm-val": "test agent", "dm-cc": "a member is revoked or expired",
        "dm-gone": "a member is revoked or expired", "g-stale": "quiet for 7+ days",
        "room-selftest": "archived by you",  # the hidden self-test room (TASK-186)
    }  # fmt: skip
    assert v["archive"]["count"] == 6
    all_text = json.dumps(await rooms_view.build(hub.db, "ayman"))
    assert (
        "oauth-claude-ai-cb7f" in all_text
    )  # only inside the search text (data-q), never as a visible label
    for sec in ("agents", "a2a"):
        assert not any(
            "oauth-claude" in x.replace(DUET, "") for x in labels(v[sec])
        )  # never the id as the name


async def test_chips_initials_and_the_quiet_rule_needs_seven_days(hub):
    await world(hub)
    await agent(hub, "slackish", "spectre")
    await room(hub, "dm-sp", ["ayman", "slackish"], kind="dm")
    await say(hub, "dm-sp", "slackish", iso(days=6))
    await read_all(hub, "dm-sp")
    v = sections(await rooms_view.build(hub.db, "ayman"))
    sp = next(r for r in v["agents"]["rows"] if r["id"] == "dm-sp")
    assert sp["chips"] == ["Slack bridge"] and sp["reason"] is None  # 6 days: still current
    duet = next(r for r in v["agents"]["rows"] if r["id"] == "dm-duet")
    assert duet["chips"] == ["Claude app"] and duet["avatar"] == "DU"
    assert next(r for r in v["agents"]["rows"] if r["id"] == "g-direct")["avatar"] == "#"


async def test_unread_sorts_first_and_totals_per_section_but_unread_rescues_a_quiet_room(hub):
    await world(hub)
    await say(
        hub, "dm-duet", "oauth-claude-ai-cb7f", iso(hours=5)
    )  # older than dm-lib's last message
    await say(
        hub, "g-stale", "lead", iso(days=20)
    )  # unread in an otherwise quiet group: stays visible
    v = sections(await rooms_view.build(hub.db, "ayman"))
    assert v["agents"]["rows"][0]["label"] in (f"You ↔ {DUET}", "old-project")  # unread rows lead
    assert [r["unread"] > 0 for r in v["agents"]["rows"]] == sorted(
        [r["unread"] > 0 for r in v["agents"]["rows"]], reverse=True
    )
    assert v["agents"]["unread"] == 2 and "g-stale" in {r["id"] for r in v["agents"]["rows"]}
    # then newest first among the read ones
    read = [r for r in v["agents"]["rows"] if not r["unread"]]
    assert [r["last_ts"] for r in read] == sorted((r["last_ts"] for r in read), reverse=True)
    total = (await rooms_view.build(hub.db, "ayman"))["unread"]
    assert total == sum(s["unread"] for k, s in v.items() if k != "archive")


async def test_explicit_archive_and_unarchive_are_owner_only_audited_and_keep_the_room_working(hub):
    await world(hub)
    c = await login(hub)
    assert (
        await c.post("/dashboard/channels/dm-duet/archive")
    ).status_code == 403  # no HX header: csrf
    anon = client(hub.app)
    assert (await anon.post("/dashboard/channels/dm-duet/archive", headers=HX)).status_code in (
        401,
        403,
    )
    assert (await c.post("/dashboard/channels/nope/archive", headers=HX)).status_code == 404
    r = await c.post("/dashboard/channels/dm-duet/archive", headers=HX)
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/dashboard/channels"
    v = sections(await rooms_view.build(hub.db, "ayman"))
    assert {x["id"]: x["reason"] for x in v["archive"]["rows"]}["dm-duet"] == "archived by you"
    html = (await c.get("/dashboard/channels")).text
    html += (await c.get("/dashboard/chat/fold/archive")).text  # the closed fold's rows
    assert "Archive" in html and 'hx-post="/dashboard/channels/dm-duet/unarchive"' in html
    # the room is only filed away in the console: the hub still accepts messages (this is not rooms.archived_at)
    assert (await hub.db.fetchone("SELECT archived_at FROM rooms WHERE id='dm-duet'"))[
        "archived_at"
    ] is None
    # an automatic-archive room can be pulled back out, and then stays out
    assert "dm-val" in {x["id"] for x in v["archive"]["rows"]}
    assert (await c.post("/dashboard/channels/dm-val/unarchive", headers=HX)).status_code == 204
    v = sections(await rooms_view.build(hub.db, "ayman"))
    assert "dm-val" in {x["id"] for x in v["agents"]["rows"]} and "dm-val" not in {
        x["id"] for x in v["archive"]["rows"]
    }
    assert (await c.post("/dashboard/channels/dm-duet/unarchive", headers=HX)).status_code == 204
    assert "dm-duet" in {
        x["id"] for x in sections(await rooms_view.build(hub.db, "ayman"))["agents"]["rows"]
    }
    acts = [
        r["action"]
        for r in await hub.db.fetchall(
            "SELECT action FROM audit_log WHERE action LIKE 'console.room.%' ORDER BY at"
        )
    ]
    assert acts == ["console.room.archive", "console.room.unarchive", "console.room.unarchive"]


async def test_the_page_renders_sections_archive_collapsed_and_filter_hooks(hub):
    await world(hub)
    c = await login(hub)
    html = (await c.get("/dashboard/channels")).text
    order = [
        html.index(t)
        for t in (
            'class="rl-sec cgroup"',
            'data-sec="system"',
            'data-sec="a2a"',
            'data-sec="archive"',
        )
    ]
    assert order == sorted(order)
    assert (
        'id="rl-filter"' in html
        and "/dashboard/dm" in html
        and 'id="new-dm"' in html
        and "+ New channel" in html
    )
    for sec in (
        "archive",
        "a2a",
    ):  # TASK-187: the Archive AND the agent-to-agent DMs are collapsed by default
        tag = html[html.index(f'<details class="rl-sec rl-fold cfold rl-{sec}"') :].split(">", 1)[0]
        assert "open" not in tag.split()
    row = next(x for x in html.split('<li class="rl-row') if f'<b class="ctitle">{DUET}</b>' in x)
    assert (
        'data-q="' in row and "oauth-claude-ai-cb7f" in row.split('data-q="')[1].split('"')[0]
    )  # typing the id or alias finds it
    assert "duet" in row.split('data-q="')[1].split('"')[0]
    assert (
        "rooms-list.js" in html and "<script>" not in html.split("<main")[1]
    )  # CSP: no inline script


async def test_new_dm_picker_lists_readable_agents_without_test_agents(hub):
    await world(hub)
    c = await login(hub)
    html = (await c.get("/dashboard/dm")).text
    assert (
        "/dashboard/dm/oauth-claude-ai-cb7f" in html
        and f">{DUET}<" in html
        and "Claude app" in html
    )
    assert "/dashboard/dm/lead" in html and ">Lead<" in html
    for hidden in ("redteam", "val-x"):
        assert f"/dashboard/dm/{hidden}" not in html
    assert (await client(hub.app).get("/dashboard/dm")).status_code in (303, 401)


async def test_the_existing_palette_still_gets_room_labels(hub):
    await world(hub)
    c = await login(hub)
    data = (await c.get("/dashboard/palette.json")).json()
    assert any(r["id"] == "g-direct" for r in data["rooms"])


async def test_filter_text_names_members_of_small_rooms_but_not_the_big_feeds(hub):
    await world(hub)
    html = (await (await login(hub)).get("/dashboard/channels")).text

    def q_of(label):
        row = next(
            x for x in html.split('<li class="rl-row') if f'<b class="ctitle">{label}</b>' in x
        )
        return row.split('data-q="')[1].split('"')[0]

    assert "duet" in q_of("agents-direct") and "lead" in q_of(
        "agents-direct"
    )  # 3 members: searchable
    assert "duet" not in q_of("#ops") and "oauth-claude" not in q_of(
        "#general"
    )  # the feed has everyone in it


async def test_the_preview_shows_no_markdown_marks(hub):
    await agent(hub, "lead", "claude_code", "Lead")
    await room(hub, "dm:ayman:lead", ["ayman", "lead"], kind="dm")
    await say(hub, "dm:ayman:lead", "lead", iso(), "## Report\n**23:30**: `hub.db` and __init__")
    c = await login(hub)
    page = (await c.get("/dashboard/channels")).text
    assert (
        "Report 23:30: hub.db and __init__" in page and "**23:30**" not in page.split('"cprev"')[1]
    )
    hits = (await c.get("/dashboard/chat/find?q=23:30")).text
    assert "Report 23:30: hub.db" in hits and "**" not in hits


async def test_the_preview_shows_the_words_of_a_link_and_of_struck_text(hub):
    await agent(hub, "lead", "claude_code", "Lead")
    await room(hub, "dm:ayman:lead", ["ayman", "lead"], kind="dm")
    text = "read [the plan](https://example.com/p) not ~~the old one~~, a[0](x) ~~ stays"
    await say(hub, "dm:ayman:lead", "lead", iso(), text)
    page = (await (await login(hub)).get("/dashboard/channels")).text
    assert "read the plan not the old one, a[0](x) ~~ stays" in page.split('"cprev"')[1]
