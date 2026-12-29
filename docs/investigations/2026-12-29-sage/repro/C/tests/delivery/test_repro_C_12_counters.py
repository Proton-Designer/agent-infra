# ruff: noqa
"""Item 12: every counter of "for you", over one and the same inbox. A failure = the counters disagree / count what is over."""
import pytest
from hub.delivery import briefing, inbox, queue, unread
from hub.messages import roles
from hub.teams import blocked
from tests.delivery.conftest import add_message, hub  # noqa
from hub.messages.system_posts import _ensure_dm

pytestmark = pytest.mark.asyncio
ME = "me1"


async def base(hub):
    tok = await hub.make(ME, scopes=["hub:read", "hub:send", "hub:tasks"])
    await hub.make("peer", scopes=["hub:read", "hub:send", "hub:tasks"])
    return tok


async def counts(hub):
    db = hub.db
    ring = await inbox.fetch_inbox(db, ME, since=None, room=None, mentions_only=True, limit=100)
    scoped = await inbox.fetch_inbox(db, ME, since=None, room=None, mentions_only=False, limit=100, addressed=True)
    b = (await briefing.build(db, ME))["summary"]
    return {
        "peek hook (for_me)": (await inbox.peek_counts(db, ME))["for_me"],
        "doorbell / hub-wait / session start (mentions_only)": len(ring),
        "wait_for_message (scoped)": len(scoped),
        "briefing": 0 if b.startswith("Nothing") else int(b.split()[0]),
        "role load": await roles._unread(db, ME),
        "unread alarm": len(await unread._unread(db, ME, "")),
        "queue position": await queue.position(db, ME, 10**9),
        "blocked in a command": await blocked.waiting_since(db, ME, ""),
    }


async def agree(hub, case, want):
    got = await counts(hub)
    print(f"\nCASE {case}: " + "; ".join(f"{k}={v}" for k, v in got.items()))
    assert set(got.values()) == {want}, got


async def test_plain_dm_all_agree(hub):
    await base(hub)
    async with hub.db.write() as c:
        room = await _ensure_dm(c, "peer", ME)
    await add_message(hub, "peer", room=room, body="x")
    await agree(hub, "one plain DM", 1)


async def test_old_ops_system_lines_count_nowhere(hub):
    await base(hub)
    for _ in range(5):
        await add_message(hub, "system", room="room-ops", kind="system", body="A machine is quiet.")
    await agree(hub, "five #ops lines, not followed", 0)


async def test_ops_lines_when_the_room_is_followed(hub):
    await base(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET notify='all' WHERE room_id='room-ops' AND agent_id=?", (ME,))
    for _ in range(5):
        await add_message(hub, "system", room="room-ops", kind="system", body="A machine is quiet.")
    await agree(hub, "five #ops lines, room followed (notify=all)", 0)


async def test_a_mention_in_a_room_i_muted(hub):
    await base(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET notify='none' WHERE room_id='room-ops' AND agent_id=?", (ME,))
    await add_message(hub, "peer", room="room-ops", body="x", mentions=[ME])
    await agree(hub, "one @mention in a muted room", 0)


async def test_a_status_line_of_the_hub_about_my_own_card(hub):
    """A card of mine in progress is work I have, not something waiting for me."""
    tok = await base(hub)
    mid, _ = await add_message(hub, ME, room="room-general", kind="task", body="my card", task=True)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='working', assignee_id=? WHERE message_id=?", (ME, mid))
    await agree(hub, "one card of mine in progress, nothing unread", 0)


async def test_a_mention_already_handed_over_by_wait_for_message(hub):
    await base(hub)
    await add_message(hub, "peer", room="room-general", body="x", mentions=[ME])
    from hub.mcp.tools import _mark_waited
    shown = await inbox.fetch_inbox(hub.db, ME, since=None, room=None, mentions_only=False, limit=20, addressed=True)
    assert len(shown) == 1
    await _mark_waited(hub.app.state, type("C", (), {"agent_id": ME})(), shown)
    await agree(hub, "one @mention that wait_for_message has returned", 0)


async def test_a_message_my_last_session_displayed(hub):
    """The hub remembers it as displayed (the unread alarm honours that); a new session, or 256 KB of transcript later, `shown` is empty."""
    await base(hub)
    async with hub.db.write() as c:
        room = await _ensure_dm(c, "peer", ME)
    mid, _ = await add_message(hub, "peer", room=room, body="x")
    await inbox.record_displayed(hub.db, ME, [mid])
    await agree(hub, "one DM displayed in the chat by channel push", 0)


async def test_an_unclaimed_task_that_someone_else_must_take(hub):
    """A read message that mentions me and carries a backlog card stays "for you" in the briefing until someone claims it."""
    await base(hub)
    mid, seq = await add_message(hub, "peer", room="room-general", kind="task", body="card", mentions=[ME], task=True)
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET assignee_id='peer' WHERE message_id=?", (mid,))
        await c.execute("UPDATE members SET last_read_seq=? WHERE agent_id=?", (seq, ME))
    await agree(hub, "a read @mention with somebody else's backlog card", 0)


async def test_the_one_for_me_is_on_the_first_page(hub):
    """read_inbox is oldest first over all rooms: 25 old #ops lines fill the page the nudge sends the agent to."""
    await base(hub)
    for _ in range(25):
        await add_message(hub, "system", room="room-ops", kind="system", body="A machine is quiet.")
    async with hub.db.write() as c:
        room = await _ensure_dm(c, "peer", ME)
    mid, _ = await add_message(hub, "peer", room=room, body="x")
    page = await inbox.fetch_inbox(hub.db, ME, since=None, room=None, mentions_only=False, limit=20)
    n = (await inbox.peek_counts(hub.db, ME))["for_me"]
    assert mid in [m["id"] for m in page], f"nudge says {n} for you; read_inbox returns {len(page)} rows, rooms {sorted({m['room'] for m in page})}"
