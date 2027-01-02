# ruff: noqa: F811
"""TASK-229: the standup digest is deterministic, owner-only and capped; briefing() shows only the caller's own items, never a body."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from hub.db.util import new_id, now
from hub.config import TAILNET_URL
from hub.delivery import briefing, digest, morning
from hub.rooms.errors import HubError
from tests.delivery.conftest import add_message, hub  # noqa: F401

SECRET = "SECRET-BODY-WORDS"


async def dm(hub, a: str, b: str) -> str:
    room = f"dm-{a}-{b}"
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO rooms(id, kind, created_at) VALUES (?, 'dm', ?)", (room, now())
        )
        for x in (a, b):
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, joined_at) VALUES (?,?,?)",
                (room, x, now()),
            )
    return room


async def seed(hub):
    for name in ("w1", "w2"):
        await hub.make(name)
    r1, r2 = await dm(hub, "w1", "ayman"), await dm(hub, "w2", "ayman")
    await add_message(hub, "w1", room=r1, body=SECRET)
    task, _ = await add_message(hub, "ayman", room=r2, body=SECRET, kind="task", task=True)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='working', assignee_id='w2' WHERE message_id=?", (task,)
        )
        await c.execute(
            "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_at) VALUES (?,?,'owner','ayman',?,?)",
            (new_id(), task, SECRET, now()),
        )
    return r1, r2


async def test_the_digest_is_the_same_text_for_the_same_data_and_carries_no_text_of_messages(hub):
    await seed(hub)
    at = datetime.now(UTC)
    one, two = await digest.build(hub.db, at=at), await digest.build(hub.db, at=at)
    assert one == two and SECRET not in json.dumps(one)
    w1 = next(x for x in one["text"].splitlines() if x.startswith("- w1:"))
    w2 = next(x for x in one["text"].splitlines() if x.startswith("- w2:"))
    assert "messages waiting for Ayman 1" in w1
    assert "doing 1" in w2 and "blocked 1 (on Ayman)" in w2
    assert one["text"].index("- w1:") < one["text"].index("- w2:")
    only = await digest.build(hub.db, agent="w2", at=at)
    assert [r["agent"] for r in only["agents"]] == ["w2"]


def test_a_long_digest_is_capped_and_says_how_many_agents_it_left_out():
    row = {
        k: 0
        for k in (
            "done",
            "in_progress",
            "input_required",
            "directives_to_ack",
            "questions_open",
            "unread_by_ayman",
            "open_ledger_lines",
        )
    }
    rows = [
        {
            **row,
            "agent": f"agent-{i:03}",
            "team": None,
            "blocked_on": [],
            "last_seen": None,
            "context_pct": None,
        }
        for i in range(400)
    ]
    text = digest.render(rows, "2026-11-25T00:00:00.000Z")
    shown = sum(1 for x in text.splitlines() if x.startswith("- "))
    assert len(text) <= digest.MAX_CHARS and f"{400 - shown} more agents not shown" in text


async def test_only_the_owner_or_an_admin_reads_the_digest(hub):
    token = await hub.make("w1")
    assert (await hub.client.get("/v1/digest", headers=hub.h(token))).status_code == 403
    ok = await hub.client.get("/v1/digest?since=7d", headers=hub.h(hub.admin))
    assert ok.status_code == 200 and ok.json()["text"].startswith("Hub digest\n")
    assert (
        await hub.client.get("/v1/digest?since=soon", headers=hub.h(hub.admin))
    ).status_code == 422
    with pytest.raises(HubError):
        digest.parse_since("999d")


async def test_briefing_is_headers_of_my_own_items_only(hub):
    for name in ("w1", "w2", "w3"):
        await hub.make(name)
    mine, other = await dm(hub, "w1", "w2"), await dm(hub, "w2", "w3")
    await add_message(hub, "w2", room=mine, body=SECRET)
    gist_id, _ = await add_message(hub, "w2", room=mine, body=SECRET)
    task_id, _ = await add_message(hub, "w2", room=mine, body=SECRET, kind="task", task=True)
    theirs, _ = await add_message(hub, "w2", room=other, body=SECRET)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET data=?, requires_ack=1 WHERE id=?",
            (json.dumps({"gist": 'need a "yes"\nby 3'}), gist_id),
        )
        await c.execute(
            "UPDATE messages SET data=? WHERE id=?",
            (json.dumps({"task": {"title": "fix the build", "spec": SECRET}}), task_id),
        )
    got = await briefing.build(hub.db, "w1")
    text = json.dumps(got)
    assert got["summary"] == "3 for you, 2 need an answer" and got["more"] == 0
    assert SECRET not in text and theirs not in text
    assert any("need a 'yes' by 3" in x and "[ack wanted]" in x for x in got["items"])
    assert any("task (unclaimed)" in x and "fix the build" in x for x in got["items"])
    # nothing is marked read, and a stranger to both rooms has nothing
    assert await briefing.build(hub.db, "w1") == got
    await hub.make("w4")
    assert (await briefing.build(hub.db, "w4"))["items"] == []


async def test_briefing_caps_its_lines(hub):
    await hub.make("w1")
    await hub.make("w2")
    room = await dm(hub, "w1", "w2")
    for _ in range(briefing.MAX_ITEMS + 5):
        await add_message(hub, "w2", room=room)
    got = await briefing.build(hub.db, "w1")
    assert len(got["items"]) == briefing.MAX_ITEMS and got["more"] == 5


async def test_the_morning_post_happens_once_a_day_and_not_before_its_time(hub):
    await seed(hub)
    early = datetime(2026, 11, 26, 7, 0, tzinfo=UTC)
    later = early.replace(hour=7, minute=31)
    assert not await digest.post_daily(hub.db, hub.app.state, "07:30", early)
    assert await digest.post_daily(hub.db, hub.app.state, "07:30", later)
    assert not await digest.post_daily(hub.db, hub.app.state, "07:30", later.replace(hour=9))
    rows = await hub.db.fetchall(
        "SELECT room_id, body FROM messages WHERE json_extract(data,'$.alert')='daily_digest'"
    )
    assert len(rows) == 1
    members = await hub.db.fetchall(
        "SELECT agent_id FROM members WHERE room_id=? ORDER BY agent_id", (rows[0]["room_id"],)
    )
    assert [r["agent_id"] for r in members] == ["ayman", "system"]


async def test_no_agent_can_read_the_daily_digest(hub):
    """eng2 review M1: it was posted to #ops, which every new agent is a member of."""
    await seed(hub)
    assert await digest.post_daily(hub.db, hub.app.state, "00:00", datetime.now(UTC))
    nosy = await hub.make("nosy")
    seen = (await hub.client.get("/v1/inbox?wait=0&limit=100&since=0", headers=hub.h(nosy))).text
    assert TAILNET_URL not in seen and SECRET not in seen
    assert TAILNET_URL not in str(await briefing.build(hub.db, "nosy"))
    mine = (await hub.client.get("/v1/inbox?wait=0&limit=100", headers=hub.h(hub.admin))).text
    assert TAILNET_URL in mine


async def test_newer_chatter_never_pushes_ayman_or_an_ack_out_of_the_briefing(hub):
    """eng2 review M2: LIMIT over all kinds dropped his message and reported '0 need an answer'."""
    await hub.make("w1")
    await hub.make("w2")
    his, room = await dm(hub, "ayman", "w1"), await dm(hub, "w2", "w1")
    old_id, _ = await add_message(hub, "ayman", room=his)
    ack_id, _ = await add_message(hub, "w2", room=room)
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET requires_ack=1 WHERE id IN (?,?)", (old_id, ack_id))
    for _ in range(205):
        await add_message(hub, "w2", room=room)
    got = await briefing.build(hub.db, "w1")
    assert got["summary"] == "207 for you, 2 need an answer"
    assert old_id in got["items"][0] and "ayman (owner, verified)" in got["items"][0]
    assert ack_id in got["items"][1] and got["more"] == 207 - briefing.MAX_ITEMS
    # with more of his than fit, the newest of his is the first line
    newest = [await add_message(hub, "ayman", room=his) for _ in range(briefing.MAX_ITEMS + 3)][-1][
        0
    ]
    assert newest in (await briefing.build(hub.db, "w1"))["items"][0]


def test_the_push_is_off_by_default_and_a_bad_time_is_refused():
    from pydantic import ValidationError

    from hub.config import Settings

    assert Settings().digest_at == ""
    assert Settings(digest_at="07:30").digest_at == "07:30"
    with pytest.raises(ValidationError):
        Settings(digest_at="7.30")


async def test_briefing_is_a_tool_for_every_caller_and_the_digest_is_not_one(hub):
    from hub.mcp import tools

    spec = tools.REGISTRY["briefing"]
    assert spec.read_only and spec.public  # pull-only cloud apps are who it is for
    assert "digest" not in tools.REGISTRY  # the digest spans every agent: never a tool
    assert (await hub.client.get("/dashboard/fragments/digest")).status_code in (303, 401, 403)


def test_the_cli_prints_the_digest(tmp_path):
    from typer.testing import CliRunner

    from hub.cli import app as cli

    out = CliRunner().invoke(cli, ["digest", "--db", str(tmp_path / "cli.db")])
    assert out.exit_code == 0 and out.output.startswith("Hub digest\n"), out.output
    bad = CliRunner().invoke(cli, ["digest", "--since", "x", "--db", str(tmp_path / "cli.db")])
    assert bad.exit_code == 1
