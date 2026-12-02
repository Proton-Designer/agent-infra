"""TASK-213: a sender learns whether its message was delivered, is queued behind the recipient's turn (with an estimate only when
there is history for one), or cannot be delivered; only the sender can ask about a message."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.delivery import queue, receipts

pytestmark = pytest.mark.asyncio
WORK = ["hub:read", "hub:send", "hub:tasks"]
NOW = datetime(2026, 11, 26, 6, 0, tzinfo=UTC)


def iso(seconds: float, base: datetime | None = None) -> str:
    return (
        ((base or datetime.now(UTC)) + timedelta(seconds=seconds))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


async def presence(h, aid: str, status: str, connected: int = 1, seen: float = 0) -> None:
    async with h.db.write() as c:
        await c.execute(
            "UPDATE presence SET status=?, connected=?, heartbeat_at=? WHERE agent_id=?",
            (status, connected, iso(seen), aid),
        )


async def history(h, aid: str, lengths: list[int], open_for: float | None = None) -> None:
    async with h.db.write() as c:
        for i, n in enumerate(lengths):
            start = -10000 + i * 600
            await c.execute(
                "INSERT INTO agent_turns(agent_id, started_at, ended_at) VALUES (?,?,?)",
                (aid, iso(start), iso(start + n)),
            )
        if open_for is not None:
            await c.execute(
                "INSERT INTO agent_turns(agent_id, started_at) VALUES (?,?)", (aid, iso(-open_for))
            )


async def dm(h, token: str, to: str, text: str = "hello") -> dict:
    r = await h.client.post(f"/v1/dm/{to}/messages", json={"body": text}, headers=h.h(token))
    assert r.status_code == 201, r.text
    return r.json()


async def status(h, token: str, mid: str):
    return await h.client.get(f"/v1/messages/{mid}/status", headers=h.h(token))


async def two(h) -> tuple[str, str]:
    return await h.make("boss", scopes=WORK), await h.make("worker", scopes=WORK)


async def test_busy_recipient_is_queued_with_position_and_estimate(hub) -> None:
    boss, worker = await two(hub)
    await presence(hub, "worker", "busy")
    await history(hub, "worker", [200, 300, 400], open_for=100)
    first = await dm(hub, boss, "worker", "one")
    second = await dm(hub, boss, "worker", "two")
    d = second["delivery"]
    assert d["state"] == "queued" and d["position"] == 1 and first["delivery"]["position"] == 0
    assert d["eta_s"] == 200 and d["check_after_s"] == 200
    s = (await status(hub, boss, second["id"])).json()
    assert (
        s["state"] == "queued"
        and s["position"] == 1
        and s["eta_s"] is not None
        and s["recipients"][0]["agent"] == "worker"
    )
    # the recipient reads: queued clears, then "read"
    assert (await hub.client.get("/v1/inbox", headers=hub.h(worker))).status_code == 200
    async with hub.db.write() as c:  # its read cursor moves past the message (what read_inbox does)
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE agent_id='worker'", (second["seq"],)
        )
    s = (await status(hub, boss, second["id"])).json()
    assert s["state"] in ("read", "working") and "eta_s" not in s and "position" not in s


async def test_no_history_or_a_turn_past_its_usual_length_means_no_estimate(hub) -> None:
    boss, _worker = await two(hub)
    await presence(hub, "worker", "busy")
    await history(hub, "worker", [200, 300], open_for=10)  # two turns are not enough
    d = (await dm(hub, boss, "worker"))["delivery"]
    assert d["state"] == "queued" and d["eta_s"] is None and d["check_after_s"] == 120
    await history(hub, "worker", [100])
    async with hub.db.write() as c:
        await c.execute("UPDATE agent_turns SET started_at=? WHERE ended_at IS NULL", (iso(-5000),))
    assert (await dm(hub, boss, "worker"))["delivery"]["eta_s"] is None


async def test_idle_is_delivered_and_a_gone_recipient_is_offline(hub) -> None:
    boss, _worker = await two(hub)
    await presence(hub, "worker", "idle")
    sent = await dm(hub, boss, "worker")
    assert sent["delivery"] == {"state": "delivered", "check_after_s": 60}
    await presence(hub, "worker", "busy", connected=0, seen=-4000)  # said busy, then vanished
    d = (await dm(hub, boss, "worker"))["delivery"]
    assert d["state"] == "offline" and d["last_seen"] and d["check_after_s"] == 600
    assert (await status(hub, boss, sent["id"])).json()["state"] == "offline"


async def test_the_supervisors_reading_of_the_screen_wins_while_fresh(hub) -> None:
    boss, _worker = await two(hub)
    await presence(hub, "worker", "idle")

    async def member(state: str, identity: str | None, age: float) -> None:
        async with hub.db.write() as c:
            await c.execute("DELETE FROM team_member_state")
            await c.execute(
                "INSERT INTO team_member_state(team_id, agent_id, state, reported_at, identity) VALUES ('t','worker',?,?,?)",
                (state, iso(-age), identity),
            )

    await member("busy", "ok", 10)
    assert (await dm(hub, boss, "worker"))["delivery"]["state"] == "queued"
    await member("busy", "ok", 500)  # stale: presence decides
    assert (await dm(hub, boss, "worker"))["delivery"]["state"] == "delivered"
    await member("busy", "lost", 10)  # no hub identity: nothing can reach it
    assert (await dm(hub, boss, "worker"))["delivery"]["state"] == "offline"
    await member("down", None, 10)
    assert (await dm(hub, boss, "worker"))["delivery"]["state"] == "offline"


async def test_only_the_sender_may_ask(hub) -> None:
    boss, worker = await two(hub)
    other = await hub.make("other", scopes=WORK)
    sent = await dm(hub, boss, "worker")
    assert (await status(hub, boss, sent["id"])).status_code == 200
    for token in (worker, other):
        assert (await status(hub, token, sent["id"])).status_code == 404
    assert (await status(hub, boss, "nope")).status_code == 404


async def test_turns_are_recorded_from_presence_changes(hub) -> None:
    await two(hub)
    for status_, at in (
        ("busy", 0),
        ("busy", 5),
        ("idle", 120),
        ("idle", 130),
        ("busy", 200),
        ("away", 230),
        ("busy", 300),
    ):
        await queue.turn(hub.db, "worker", status_, NOW + timedelta(seconds=at))
    rows = [
        dict(r)
        for r in await hub.db.fetchall("SELECT started_at, ended_at FROM agent_turns ORDER BY id")
    ]
    assert [r["ended_at"] is None for r in rows] == [
        False,
        True,
    ]  # one finished (120 s), the forgotten one dropped, one open
    await queue.turn(
        hub.db, "worker", "busy", NOW + timedelta(hours=5)
    )  # the open one was never closed: replaced
    assert len(await hub.db.fetchall("SELECT 1 FROM agent_turns WHERE ended_at IS NULL")) == 1
    await hub.app.state.presence.set_status("boss", "busy", None, None)
    await hub.app.state.presence.set_status("boss", "idle", None, None)
    assert (await hub.db.fetchone("SELECT ended_at FROM agent_turns WHERE agent_id='boss'"))[
        "ended_at"
    ]


async def test_the_console_shows_queued_and_the_plain_receipts_do_not_change(hub) -> None:
    boss, _worker = await two(hub)
    await presence(hub, "worker", "busy")
    await history(hub, "worker", [200, 300, 400], open_for=100)
    sent = await dm(hub, boss, "worker")
    room = (await hub.db.fetchone("SELECT room_id FROM messages WHERE id=?", (sent["id"],)))[
        "room_id"
    ]
    shown = (await receipts.for_room(hub.db, room, owner="boss", queued=True))["messages"][
        sent["id"]
    ]
    assert shown["state"] == "queued" and shown["queued"] == 1 and shown["eta_s"] == 200
    plain = (await receipts.for_room(hub.db, room, owner="boss"))["messages"][sent["id"]]
    assert plain["state"] == "sent" and plain["queued"] == 0


async def test_the_tool_text_tells_agents_not_to_resend() -> None:
    from hub.mcp import tools

    send, ask = tools.REGISTRY["send"].description, tools.REGISTRY["message_status"].description
    assert (
        "WILL be read" in send
        and "never resend" in send
        and "never assume it is offline" in send
        and "message_status" in send
    )
    assert "do not resend" in ask and "MY OWN" in ask and "check_after_s" in ask


async def test_a_public_or_external_caller_cannot_ask_even_about_its_own_message(hub) -> None:
    """eng1 review M1: the status shows when others received and read, which cloud connectors are not told."""
    lead = await hub.make("lead", scopes=WORK)
    for tier in ("public", "external"):
        cloud = await hub.make(f"cloud-{tier}", tier, scopes=["hub:read", "hub:send"])
        async with hub.db.write() as c:
            await c.execute("UPDATE agents SET contact_policy='open'")
        if tier == "external":  # it cannot open a DM, only answer in one it is already in
            opened = await hub.client.post(
                f"/v1/dm/cloud-{tier}/messages", headers=hub.h(lead), json={"body": "hi"}
            )
            assert opened.status_code == 201, opened.text
        r = await hub.client.post("/v1/dm/lead/messages", headers=hub.h(cloud), json={"body": "x"})
        assert r.status_code == 201 and "delivery" not in r.json(), r.text
        got = await hub.client.get(f"/v1/messages/{r.json()['id']}/status", headers=hub.h(cloud))
        assert (
            got.status_code == 403 and "delivered_at" not in got.text and "read_at" not in got.text
        )
    from hub.mcp import tools

    assert tools.REGISTRY["message_status"].public is False


async def test_a_message_to_an_agent_that_cannot_be_woken_says_so(hub):
    """WAKE-GAP: a Claude Code agent with no wake and nobody listening reads a DM only at its next turn; the sender is told."""
    h = hub
    boss, _ = await two(h)
    await h.make("deaf", scopes=WORK)
    async with h.db.write() as c:
        await c.execute("UPDATE agents SET kind='claude_code' WHERE id='deaf'")
    await presence(h, "deaf", "idle", connected=0, seen=-3600)
    sent = await dm(h, boss, "deaf")
    assert sent["delivery"]["wakeable"] is False
    assert sent["delivery"]["note"] == "not wakeable: will be read at its next turn"
    got = (await status(h, boss, sent["id"])).json()
    assert got["recipients"][0]["note"] == queue.NOT_WAKEABLE_NOTE
    # a registered tmux wake is a route: no note
    async with h.db.write() as c:
        await c.execute(
            "UPDATE agents SET wake=? WHERE id='deaf'",
            ('{"type":"tmux","target":{"session_id":"s"}}',),
        )
    again = await dm(h, boss, "deaf")
    assert "wakeable" not in again["delivery"] and "note" not in again["delivery"]
    # a live connection counts as listening, even with no wake
    async with h.db.write() as c:
        await c.execute("UPDATE agents SET wake=NULL WHERE id='deaf'")
    await presence(h, "deaf", "idle", connected=1)
    live = await dm(h, boss, "deaf")
    assert "wakeable" not in live["delivery"]


async def test_the_system_panel_names_a_team_member_that_cannot_be_woken(hub) -> None:
    """WAKE-GAP: a member with no wake and no listener is a System warning; a registered wake (or a bare unseen agent) is not."""
    from hub.agents import wakeless
    from hub.console import home

    await hub.make("lead9", scopes=WORK)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET kind='claude_code' WHERE id='lead9'")
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('t9','T9','mini','running',?,?)",
            (iso(0), iso(0)),
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('t9','lead9','Lead','opus',?)",
            (iso(0),),
        )
    await presence(hub, "lead9", "idle", connected=0, seen=-3600)
    assert await wakeless.agents(hub.db) == ["lead9"]
    panel = await home.system_panel(hub.db, hub.app.state, [])
    assert any(
        p["key"] == "wakeless" and "lead9 cannot be woken" in p["text"] for p in panel["problems"]
    )
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET wake=? WHERE id='lead9'",
            ('{"type":"tmux","target":{"session_id":"s"}}',),
        )
    assert await wakeless.agents(hub.db) == []
